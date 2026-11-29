"""Один asyncio-процесс: FastAPI, long polling aiogram и APScheduler в одном цикле событий."""
from __future__ import annotations

import asyncio
import logging
import sqlite3
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.types import (BotCommand, BotCommandScopeAllChatAdministrators, BotCommandScopeAllGroupChats,
                           BotCommandScopeAllPrivateChats, InlineKeyboardButton, InlineKeyboardMarkup,
                           LinkPreviewOptions)
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from . import bot as bot_handlers
from . import demo, digest, engine
from .analyst import Analyst
from .llm_cli import Cli
from .avatars import Avatars
from .budget import Budget
from .admin import router as admin_router
from .clock import Clock, iso, utcnow
from .db import Database
from .ghapp import ROLES, GitHubApp, load_creds
from .github import GitHub
from .incidents import IncidentService
from .install import refresh_visibility
from .install import router as install_router
from .notifier import Notifier
from .rules import Rules
from .sim import Sim
from .sim_scenarios import load as load_scenarios
from .settings import Settings, load_settings
from .web import router as web_router
from .wizard import router as wizard_router
from .webhook import router as webhook_router

log = logging.getLogger("kodogochi")
RETENTION = timedelta(days=30)
LOG_RETENTION = timedelta(days=7)
GROUP_COMMANDS = [BotCommand(command="pet", description="Как там питомец"),
                  BotCommand(command="break", description="Демо: сломать сборку"),
                  BotCommand(command="fix", description="Демо: починить"),
                  BotCommand(command="ask", description="Спросить про сборки и PR: /ask вопрос"),
                  BotCommand(command="me", description="Привязать свой логин GitHub: /me логин"),
                  BotCommand(command="help", description="Что я умею")]
ADMIN_COMMANDS = GROUP_COMMANDS + [
    BotCommand(command="digest", description="Итоги за сутки"),
    BotCommand(command="connect", description="Подключить GitHub"),
    BotCommand(command="deep", description="Разбор с ИИ: /deep on или off"),
    BotCommand(command="unme", description="Освободить чужой логин: /unme логин"),
    BotCommand(command="name", description="Назвать питомца"),
    BotCommand(command="tz", description="Часовой пояс чата"),
    BotCommand(command="disable", description="Отключить питомца")]


@dataclass
class Ctx:
    settings: Settings
    rules: Rules
    demo_rules: Rules
    db: Database
    clock: Clock
    api: GitHub
    budget: Budget
    analyst: Analyst
    avatars: Avatars
    bot: Bot | None = None
    bot_username: str | None = None
    notifier: Notifier | None = None
    incidents: IncidentService | None = None
    sim: Sim | None = None
    apps: dict[str, GitHubApp] = field(default_factory=dict)
    code_fails: dict[int, list[datetime]] = field(default_factory=dict)
    setup_hits: dict[str, list[datetime]] = field(default_factory=dict)
    admin_fails: dict[str, list[datetime]] = field(default_factory=dict)
    _wake: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def main_app(self) -> GitHubApp | None:
        return self.apps.get("main")

    def rules_for(self, demo: bool) -> Rules:
        return self.demo_rules if demo else self.rules

    def load_apps(self) -> None:
        for role in ROLES:
            creds = load_creds(self.settings.secrets_dir, role)
            if creds is not None:
                self.apps[role] = GitHubApp(creds, self.api, self.clock.now)

    def wake_notifier(self) -> None:
        self._wake.set()

    async def say(self, chat_id: int, text: str, pet_link: bool = False) -> None:
        """Сообщение в чат вне очереди уведомлений (подключение, отключение)."""
        if self.bot is None:
            return
        markup = None
        chat = self.db.one("SELECT public_slug FROM chat WHERE chat_id = ?", chat_id)
        if pet_link and chat is not None:
            url = f"{self.settings.public_url}/p/{chat['public_slug']}"
            markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Страница питомца", url=url)]])
        try:
            await self.bot.send_message(chat_id, text, reply_markup=markup,
                                        link_preview_options=LinkPreviewOptions(is_disabled=True))
        except TelegramAPIError:
            log.warning("message to chat %s not delivered", chat_id, exc_info=True)


async def tick_all(ctx: Ctx) -> None:
    now = ctx.clock.now()
    rows = ctx.db.all("SELECT chat_id, demo FROM chat WHERE status = 'active'")
    for row in rows:
        with ctx.db.tx() as c:
            engine.tick_team(c, row["chat_id"], now, ctx.rules_for(bool(row["demo"])))
    if rows:
        ctx.wake_notifier()


def purge(ctx: Ctx) -> None:
    """Технические метки и закрытые PR — 30 суток, отключённые чаты — удаление через 30 дней."""
    now = ctx.clock.now()
    edge = iso(now - RETENTION)
    with ctx.db.tx() as c:
        c.execute("DELETE FROM event WHERE occurred_at < ?", (edge,))
        c.execute("DELETE FROM pull_request WHERE state != 'open' AND closed_at < ?", (edge,))
        c.execute("DELETE FROM incident WHERE status = 'resolved' AND resolved_at < ?", (edge,))
        c.execute("UPDATE incident SET log_tail = NULL WHERE opened_at < ?", (iso(now - LOG_RETENTION),))
        c.execute("DELETE FROM llm_usage WHERE day < ?", (edge[:10],))
        c.execute("DELETE FROM llm_chat_usage WHERE day < ?", (edge[:10],))
        c.execute("DELETE FROM qa_log WHERE asked_at < ?", (iso(now - timedelta(days=2)),))
        c.execute("DELETE FROM daily_quota WHERE local_date < ?", (edge[:10],))
        c.execute("DELETE FROM chat WHERE status = 'disabled' AND disabled_at < ?", (edge,))
        c.execute("DELETE FROM delivery WHERE received_at < ?", (iso(now - timedelta(days=7)),))
        for table in ("install_state", "manifest_state", "admin_session", "setup_session"):
            c.execute(f"DELETE FROM {table} WHERE expires_at < ?", (iso(now),))


def backup(ctx: Ctx) -> None:
    """Ежедневная копия SQLite, хранятся 7 последних."""
    folder = ctx.settings.backup_dir
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"kodogochi-v2-{utcnow():%Y%m%d}.db"
    dest = sqlite3.connect(target)
    with dest:
        ctx.db.conn.backup(dest)
    dest.close()
    for old in sorted(folder.glob("kodogochi-v2-*.db"))[:-7]:
        old.unlink()


# Обычная функция APScheduler гонит в потоке, а соединение SQLite одно на цикл событий:
# корутина выполняет тело в цикле и не вклинивается в чужую транзакцию.
async def purge_job(ctx: Ctx) -> None:
    purge(ctx)


async def backup_job(ctx: Ctx) -> None:
    backup(ctx)


async def set_menu(bot: Bot) -> None:
    """Меню команд: участникам группы только общие, администраторам ещё и настройки."""
    await bot.set_my_commands(GROUP_COMMANDS, scope=BotCommandScopeAllGroupChats())
    await bot.set_my_commands(ADMIN_COMMANDS, scope=BotCommandScopeAllChatAdministrators())
    await bot.set_my_commands([BotCommand(command="help", description="Что я умею")],
                              scope=BotCommandScopeAllPrivateChats())


async def notifier_loop(ctx: Ctx) -> None:
    while True:
        try:
            await ctx.notifier.run_once()
        except Exception:
            log.exception("notifier pass failed")
        ctx._wake.clear()
        try:
            await asyncio.wait_for(ctx._wake.wait(), ctx.settings.notify_seconds)
        except asyncio.TimeoutError:
            pass


def build_ctx(settings: Settings, bot: Bot | None = None, api: GitHub | None = None,
              clock: Clock | None = None) -> Ctx:
    db = Database(settings.db_path)
    clock = clock or Clock()
    budget = Budget(db, clock, settings.llm_daily_usd)
    cli = Cli(settings.claude_bin, settings.claude_token_file, settings.data_dir / "claude-config") \
        if settings.claude_token_file else None
    ctx = Ctx(settings=settings, rules=settings.rules(), demo_rules=settings.demo_rules(), db=db, clock=clock,
              api=api or GitHub(), budget=budget,
              analyst=Analyst(settings.config_dir, settings.anthropic_key, settings.llm_model, budget, cli=cli),
              avatars=Avatars(db, settings.static_dir / "pet"), bot=bot)
    ctx.incidents = IncidentService(ctx)
    ctx.sim = Sim(ctx, load_scenarios(settings.config_dir))
    ctx.load_apps()

    async def send(chat_id: int, avatar: str, text: str) -> int:
        return (await ctx.avatars.send(ctx.bot, chat_id, avatar, text))[0]

    ctx.notifier = Notifier(db, clock, ctx.rules_for, send, settings.public_url)
    return ctx


def create_app(settings: Settings | None = None, ctx: Ctx | None = None, background: bool = True) -> FastAPI:
    settings = settings or load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal ctx
        if ctx is None:
            bot = Bot(settings.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML)) \
                if settings.bot_token else None
            ctx = build_ctx(settings, bot=bot)
        app.state.ctx = ctx
        scheduler, tasks = None, []
        if background:
            ctx.notifier.recover()
            scheduler = AsyncIOScheduler()
            scheduler.add_job(tick_all, "interval", seconds=settings.tick_seconds, args=[ctx],
                              max_instances=1, coalesce=True)
            scheduler.add_job(demo.run_tick, "interval", seconds=settings.sim_seconds, jitter=60, args=[ctx],
                              max_instances=1, coalesce=True)
            scheduler.add_job(digest.send_due, "interval", minutes=5, args=[ctx], max_instances=1, coalesce=True)
            scheduler.add_job(refresh_visibility, "interval", hours=24, args=[ctx], max_instances=1, coalesce=True)
            scheduler.add_job(purge_job, "interval", hours=6, args=[ctx], max_instances=1)
            scheduler.add_job(backup_job, "interval", hours=24, args=[ctx], max_instances=1)
            scheduler.start()
            tasks.append(asyncio.create_task(notifier_loop(ctx)))
            tasks.append(asyncio.create_task(ctx.incidents.run_forever()))
            if ctx.bot is not None:
                me = await ctx.bot.get_me()
                ctx.bot_username = me.username
                await set_menu(ctx.bot)
                dp = Dispatcher(ctx=ctx)
                dp.include_router(bot_handlers.router)
                tasks.append(asyncio.create_task(dp.start_polling(ctx.bot, handle_signals=False)))
            log.info("started: tick=%ss apps=%s llm=%s", settings.tick_seconds, sorted(ctx.apps),
                     ctx.analyst.backend)
        yield
        for task in tasks:
            task.cancel()
        if scheduler:
            scheduler.shutdown(wait=False)
        await ctx.api.close()
        if ctx.bot is not None:
            await ctx.bot.session.close()
        ctx.db.close()

    app = FastAPI(title="Кодогочи", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.mount("/static", StaticFiles(directory=settings.static_dir), name="static")
    app.include_router(webhook_router)
    app.include_router(install_router)
    app.include_router(admin_router)
    app.include_router(wizard_router)
    app.include_router(web_router)
    return app
