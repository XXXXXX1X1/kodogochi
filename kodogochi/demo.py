"""Демо-чат: команда /demo, закреплённое описание с кнопками, реплика в тишине и тик симулятора.

Сам симулятор (коммиты и PR) в sim.py; здесь всё, что видно в Telegram.
"""
from __future__ import annotations

import hmac
import html
import logging
import secrets
from datetime import timedelta

from aiogram.exceptions import TelegramAPIError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .clock import iso, parse
from .ghapp import install_link
from .github import GitHubError
from .install import SetupError, attach_repos, guess_gate, note_wrong_guess, upsert_installation

log = logging.getLogger("kodogochi.demo")

DEMO_REPO = "kodogochi-demo"
CODE_KEY = "demo_code"
QUIET_AFTER = timedelta(minutes=60)


def demo_code(ctx) -> str:
    """Код для /demo: его показывает /admin, пока демо-приложение существует. Гасится после успешного /demo."""
    code = ctx.db.meta(CODE_KEY)
    if code is None:
        code = secrets.token_urlsafe(9)
        ctx.db.set_meta(CODE_KEY, code)
    return code


def check_code(ctx, tg_user_id: int, code: str) -> None:
    fails = guess_gate(ctx, tg_user_id)
    expected = ctx.db.meta(CODE_KEY)
    if not expected or not hmac.compare_digest(code.encode(), expected.encode()):
        note_wrong_guess(ctx, tg_user_id, fails)
        raise SetupError("Код не подошёл. Он показан на странице /admin после создания демо-приложения.")


def markup(repo: str | None = None, page_url: str | None = None) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text="Сломать сборку", callback_data="sim:break"),
             InlineKeyboardButton(text="Починить", callback_data="sim:fix")]]
    if repo and page_url:
        rows.append([InlineKeyboardButton(text="Страница питомца", url=page_url),
                     InlineKeyboardButton(text="Репозиторий", url=f"https://github.com/{repo}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def pinned_text(repo: str) -> str:
    return (f'<b>Это демо Кодогочи.</b> Я слежу за репозиторием <a href="https://github.com/{html.escape(repo)}">'
            f"{html.escape(repo)}</a>. Робот-имитатор раз в 10 минут делает настоящий коммит: иногда ломает сборку, "
            "иногда чинит. Я читаю лог и коммиты и объясняю, что случилось.\n\n"
            "Попробуйте сами: «Сломать сборку» или /break, через 1-2 минуты придёт разбор. Потом «Починить» или /fix. "
            "Ответьте на разбор вопросом или напишите /ask. Состояние питомца: /pet.\n\n"
            "Коммиты настоящие, а Аня Смирнова, Петя Волков и Вика Лебедева вымышлены: это подписи в git, не люди.")


async def find_demo_repo(ctx) -> tuple[int, dict]:
    """Установка демо-приложения с репозиторием kodogochi-demo: (id установки, сведения о репозитории)."""
    app = ctx.apps["demo"]
    for inst in await ctx.api.get("/app/installations", app.jwt(), {"per_page": 100}):
        for repo in await app.repositories(inst["id"]):
            if repo["name"] == DEMO_REPO:
                return inst["id"], repo
    raise SetupError(f"Демо-приложение не установлено на {DEMO_REPO}. Установите его (страница /admin) и повторите.")


async def setup(ctx, chat_id: int) -> str:
    """Сделать чат демо-чатом. Код уже проверен, чат заведён. Возвращает ответ для чата."""
    if ctx.main_app is None or "demo" not in ctx.apps:
        raise SetupError("Сначала нужны оба приложения GitHub: основное и демо (страница /admin).")
    demo_installation, info = await find_demo_repo(ctx)
    owner = info["owner"]["login"]
    repo = f"{owner}/{DEMO_REPO}"
    try:
        inst = await ctx.api.get(f"/repos/{repo}/installation", ctx.main_app.jwt())
    except GitHubError as exc:
        if exc.status != 404:
            raise
        raise SetupError(f"Основное приложение не установлено на {DEMO_REPO}. Установите его только на этот "
                         f"репозиторий: {install_link(ctx.main_app.creds.slug)} и повторите /demo.") from exc
    installation_id = inst["id"]
    bound = ctx.db.one("SELECT chat_id FROM installation WHERE installation_id = ?", installation_id)
    if bound is not None and bound["chat_id"] not in (None, chat_id):
        raise SetupError("Эта установка уже привязана к другому чату.")
    if [r for r in await ctx.main_app.repositories(installation_id) if r["id"] != info["id"]]:
        raise SetupError(f"Основное приложение установлено не только на {DEMO_REPO}. Оставьте в установке один "
                         "этот репозиторий, иначе демо-чат начнёт следить за чужими.")
    if ctx.db.one("SELECT 1 FROM repo WHERE chat_id = ? AND github_repo_id != ?", chat_id, info["id"]):
        raise SetupError("В этом чате уже подключены другие репозитории. Для демо нужна чистая группа.")
    upsert_installation(ctx, installation_id, owner, ctx.clock.now())
    if (await attach_repos(ctx, chat_id, installation_id)).skipped:
        raise SetupError("Демо-репозиторий уже ведёт другой чат.")
    with ctx.db.tx() as c:
        c.execute("UPDATE chat SET demo = 1, llm_mode = 'full' WHERE chat_id = ?", (chat_id,))
        c.execute("DELETE FROM meta WHERE key = ?", (CODE_KEY,))
    ctx.sim.start(chat_id, info["id"], demo_installation)
    answer = await pin_description(ctx, chat_id, repo)
    if await ctx.sim.kickoff(chat_id):
        answer += " Первую поломку уже закоммитил, разбор придёт через минуту."
    return answer


async def pin_description(ctx, chat_id: int, repo: str) -> str:
    chat = ctx.db.one("SELECT public_slug FROM chat WHERE chat_id = ?", chat_id)
    page = f"{ctx.settings.public_url}/p/{chat['public_slug']}"
    done = f"Готово: это демо-чат, слежу за {html.escape(repo)}."
    try:
        message_id, _ = await ctx.avatars.send(ctx.bot, chat_id, "happy", pinned_text(repo), markup(repo, page))
        await ctx.bot.pin_chat_message(chat_id, message_id, disable_notification=True)
    except TelegramAPIError:
        log.warning("demo description not pinned in chat %s", chat_id, exc_info=True)
        return done + " Описание закрепить не вышло: дайте мне право закреплять сообщения и повторите /demo."
    return done + " Описание закреплено."


def last_visible(ctx, chat_id: int, started_at: str, last_nudge_at: str | None) -> str:
    """Время последнего, что люди видели в ленте: инцидент, уведомление, прошлая реплика или закреп."""
    row = ctx.db.one(
        "SELECT MAX(t) AS t FROM (SELECT MAX(opened_at) t FROM incident WHERE chat_id = ?1"
        " UNION ALL SELECT MAX(resolved_at) FROM incident WHERE chat_id = ?1"
        " UNION ALL SELECT MAX(created_at) FROM notification WHERE chat_id = ?1 AND status = 'sent')", chat_id)
    return max(t for t in (row["t"], started_at, last_nudge_at) if t)


async def nudge_if_quiet(ctx, chat_id: int) -> bool:
    """Час без событий: короткая шаблонная реплика без ИИ, чтобы лента не выглядела мёртвой."""
    sim = ctx.sim.row(chat_id)
    now = ctx.clock.now()
    if sim["phase"] == "broken" and sim["forgotten"]:
        return False  # красная сборка и так держит ленту живой: питомец болеет и умирает
    if ctx.bot is None or now - parse(last_visible(ctx, chat_id, sim["started_at"], sim["last_nudge_at"])) < QUIET_AFTER:
        return False
    ctx.sim.update(chat_id, last_nudge_at=iso(now))  # отметка до отправки: реплика не повторится при сбое
    text = "Тишина, скучаю. Нажмите «Сломать сборку» или напишите /break, и я разберу, что случилось."
    try:
        await ctx.avatars.send(ctx.bot, chat_id, "sad", text, markup())
    except TelegramAPIError:
        log.warning("quiet nudge not delivered to chat %s", chat_id, exc_info=True)
        return False
    return True


async def run_tick(ctx) -> None:
    """Задача планировщика: тик симулятора и реплика в тишине для каждого включённого демо-чата."""
    ids = ctx.db.all("SELECT s.chat_id FROM sim_state s JOIN chat c ON c.chat_id = s.chat_id"
                     " WHERE s.enabled = 1 AND s.paused = 0 AND c.status = 'active'")
    for row in ids:
        await ctx.sim.tick(row["chat_id"])
        await nudge_if_quiet(ctx, row["chat_id"])
