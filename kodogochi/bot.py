"""Telegram-бот: /connect, /pet, /ask, /digest, /help, /me, /name, /tz, /deep, /disable.

В группе бот в режиме приватности и видит только команды и ответы на свои сообщения.
Подключение репозиториев идёт без личного чата: кнопка из /connect ведёт на установку GitHub App.
"""
from __future__ import annotations

import html
import json
import logging
import re
import secrets
import sqlite3
from datetime import timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (CallbackQuery, ChatMemberUpdated, InlineKeyboardButton, InlineKeyboardMarkup,
                           LinkPreviewOptions, Message)

from .art import avatar_for_view
from . import demo, qa, wizard
from .clock import iso, parse
from .digest import send_digest
from .db import load_open_prs, load_pet, migrate_chat
from .github import GitHubError
from .install import SetupError, create_state, install_url
from .render import CAPTION_LIMIT, duration, shorten
from .sim import Refused
from .rules import pr_waiting, view

log = logging.getLogger("kodogochi.bot")
router = Router()

DEFAULT_NAME = "Кодогочи"
LOGIN_RE = re.compile(r"^[a-z\d](?:[a-z\d]|-(?=[a-z\d])){0,38}$", re.I)
VIEW_TEXT = {"dead": "умер 🪦", "sleeping": "спит 😴", "sick": "болеет 🤒", "sad": "грустит 😔", "ok": "бодр 😊"}
GROUPS = {ChatType.GROUP, ChatType.SUPERGROUP}
DIGEST_COOLDOWN = timedelta(minutes=5)

HELP = """<b>Кодогочи</b>: слежу за сборками и PR в GitHub. Упала сборка — разберу лог и коммиты и скажу, что сломалось, \
чей коммит и что делать. Починили — поправлю то же сообщение.

<b>Всем</b>
/pet — как там питомец: здоровье, красные сборки, PR без ревью
/ask вопрос — спросить меня про сборки и PR (или просто ответьте на моё сообщение)
/me логин — привязать свой логин GitHub, чтобы я звал вас по имени
/help — эта подсказка
Пока админ не нажал /connect, чат не подключён: /pet, /ask, /me, /name и /tz ответят, что сначала нужен /connect.
Подключить можно и без команд, по шагам на сайте проекта (кнопка «Завести питомца»), это необязательно.

Под разбором падения есть кнопки: «Лог» (хвост лога), «Дифф» (коммит-подозреваемый), «Я чиню» (отметить, что вы \
взялись), «Флак» (сборка нестабильна, здоровье не трогаю).

<b>В демо-чате</b>
/break или кнопка «Сломать сборку» — робот-имитатор ломает сборку настоящим коммитом
/fix или кнопка «Починить» — он же чинит (после любого из двух действий пауза 5 минут)

<b>Администратору группы</b>
/digest — итоги за сутки прямо сейчас (утром они приходят сами)
/connect — подключить репозитории GitHub
/deep on или /deep off — разбор с ИИ (для приватных репозиториев выключен по умолчанию)
/unme логин — освободить логин GitHub, если его привязал не тот человек
/name имя — назвать питомца
/tz пояс — часовой пояс чата, например /tz Asia/Novosibirsk
/demo код — сделать чат демо-чатом с симулятором (код показывает страница /admin)
/sim on или /sim off — включить или выключить симулятор в демо-чате
/disable — отключить питомца"""


def kb(*rows: list[InlineKeyboardButton]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=list(rows))


async def is_admin(message_or_cb, chat_id: int, user_id: int) -> bool:
    member = await message_or_cb.bot.get_chat_member(chat_id, user_id)
    return member.status in {ChatMemberStatus.CREATOR, ChatMemberStatus.ADMINISTRATOR}


def ensure_chat(ctx, chat_id: int, owner_tg_id: int) -> None:
    """Чат заводится при первом /connect; отключённый включается заново."""
    now = ctx.clock.now()
    with ctx.db.tx() as c:
        old = c.execute("SELECT status FROM chat WHERE chat_id = ?", (chat_id,)).fetchone()
        if old is None:
            c.execute("INSERT INTO chat (chat_id, owner_tg_id, name, tz, public_slug, status, created_at)"
                      " VALUES (?, ?, ?, ?, ?, 'active', ?)",
                      (chat_id, owner_tg_id, DEFAULT_NAME, ctx.settings.default_tz, secrets.token_urlsafe(16), iso(now)))
            c.execute("INSERT INTO pet (chat_id, health, mood, ci_state, updated_at) VALUES (?, 100, 100,"
                      " 'unknown', ?)", (chat_id, iso(now)))
        elif old["status"] == "disabled":
            c.execute("UPDATE chat SET status = 'active', disabled_at = NULL, delivery_blocked = 0, owner_tg_id = ?"
                      " WHERE chat_id = ?", (owner_tg_id, chat_id))


def pet_card(ctx, chat_id: int) -> tuple[str, InlineKeyboardMarkup | None, str | None]:
    """Подпись карточки, кнопки и имя аватара (None: рисовать нечего). Длинные списки сокращаются до 1024 знаков."""
    chat = ctx.db.one("SELECT * FROM chat WHERE chat_id = ?", chat_id)
    if chat is None or chat["status"] == "disabled":
        return ("Питомца здесь пока нет. Администратор группы может завести его командой /connect.", None, None)
    repos = ctx.db.all("SELECT github_repo_id, owner, name FROM repo WHERE chat_id = ? ORDER BY owner, name", chat_id)
    if not repos:
        return (f"{html.escape(chat['name'])} ещё ничего не видит: репозитории не подключены. "
                "Администратор группы может подключить их командой /connect.", None, None)
    pet = load_pet(ctx.db.conn, chat_id)
    state = view(pet)
    names = {r["github_repo_id"]: f"{r['owner']}/{r['name']}" for r in repos}
    now = ctx.clock.now()
    incidents = ctx.db.all("SELECT repo_id, workflow_name, analysis FROM incident WHERE chat_id = ? AND status = 'open'"
                           " ORDER BY opened_at", chat_id)
    waiting = sorted((pr for pr in load_open_prs(ctx.db.conn, chat_id) if pr_waiting(pr)),
                     key=lambda pr: pr.eligible_since)
    url = f"{ctx.settings.public_url}/p/{chat['public_slug']}"

    def build(shown: int) -> str:
        lines = [f"<b>{html.escape(chat['name'])}</b> · {VIEW_TEXT[state]}",
                 f"Здоровье {bar(pet.health)} {pet.health}/100",
                 f"Настроение {bar(pet.mood)} {pet.mood}/100"]
        if incidents:
            lines.append(f"Открытые инциденты: {len(incidents)}")
            for i in incidents[:shown]:
                headline = json.loads(i["analysis"])["headline"] if i["analysis"] else "разбираюсь"
                lines.append(f"• {html.escape(names[i['repo_id']])}, {html.escape(i['workflow_name'])}: "
                             f"{html.escape(shorten(headline, 80))}")
        elif pet.ci_state == "red":
            lines.append("Сборка красная")
        if waiting:
            lines.append(f"PR без ревью: {len(waiting)}")
            for pr in waiting[:shown]:
                hours = int((now - pr.eligible_since).total_seconds() // 3600)
                title = f" «{html.escape(shorten(pr.title, 40))}»" if pr.title else ""
                lines.append(f"• #{pr.number}{title} ({html.escape(pr.author)}), ждёт {duration(hours * 60)}")
        if shown:
            lines.append("Слежу за: " + ", ".join(html.escape(n) for n in list(names.values())[:5])
                         + (f" и ещё {len(names) - 5}" if len(names) > 5 else ""))
        if chat["delivery_blocked"]:
            lines.append("⚠️ Бот не смог написать в чат — проверьте его права.")
        return "\n".join(lines)

    text = next((t for t in map(build, (3, 2, 1, 0)) if len(t) <= CAPTION_LIMIT), build(0))
    return (text, kb([InlineKeyboardButton(text="Страница", url=url),
                      InlineKeyboardButton(text="Ссылка на бейдж", callback_data="badge")]),
            avatar_for_view(state, pet.health))


def bar(value: int, width: int = 10) -> str:
    filled = round(value / 100 * width)
    return "█" * filled + "░" * (width - filled)


def unblock(ctx, chat_id: int) -> None:
    with ctx.db.tx() as c:
        c.execute("UPDATE chat SET delivery_blocked = 0 WHERE chat_id = ? AND delivery_blocked = 1", (chat_id,))


# ---------- группа ----------

async def wizard_bind(message: Message, ctx, session) -> None:
    """Группу к сессии мастера привязывает только администратор, и только одну."""
    if session["chat_id"] not in (None, message.chat.id):
        await message.reply("Эта ссылка уже привязана к другой группе. Начните заново на сайте.")
        return
    if not await is_admin(message, message.chat.id, message.from_user.id):
        wizard.note_not_admin(ctx, session["sid"])
        await message.reply("Питомца в группу должен добавить её администратор. Пусть откроет страницу "
                            "подключения и нажмёт кнопку ещё раз.")
        return
    ensure_chat(ctx, message.chat.id, message.from_user.id)
    wizard.attach_chat(ctx, session["sid"], message.chat.id, message.chat.title, message.from_user.id, session["name"])
    name = session["name"] or DEFAULT_NAME
    await message.reply(f"Привет! Я {html.escape(name)}. Вернись на сайт: остался один шаг, подключить GitHub.")


@router.message(CommandStart(), F.chat.type.in_(GROUPS))
async def group_start(message: Message, command: CommandObject, ctx):
    unblock(ctx, message.chat.id)
    payload = (command.args or "").strip()
    session = wizard.find_session(ctx, payload) if payload else None
    if session is not None:
        await wizard_bind(message, ctx, session)
        return
    await message.reply("Я Кодогочи, питомец команды. Слежу за сборками и PR в GitHub и объясняю, что сломалось. "
                        "Администратор группы подключает репозитории командой /connect (или по шагам на сайте), "
                        "все команды: /help.")


@router.message(Command("help"))
async def show_help(message: Message):
    await message.answer(HELP, link_preview_options=LinkPreviewOptions(is_disabled=True))


@router.message(Command("connect"), F.chat.type.in_(GROUPS))
async def group_connect(message: Message, ctx):
    unblock(ctx, message.chat.id)
    if not await is_admin(message, message.chat.id, message.from_user.id):
        await message.reply("Подключить репозитории может только администратор группы.")
        return
    app = ctx.main_app
    if app is None:
        await message.reply("Сервис ещё не настроен: владелец не создал GitHub App. Загляните позже.")
        return
    ensure_chat(ctx, message.chat.id, message.from_user.id)
    token = create_state(ctx, message.chat.id, message.from_user.id)
    await message.reply(
        "Нажмите кнопку, выберите репозитории, за которыми мне следить, и вернитесь сюда. "
        "Ничего копировать не нужно, ссылка действует 30 минут. "
        f"Настроить всё по шагам можно и на сайте, но это необязательно: {ctx.settings.public_url}/start",
        reply_markup=kb([InlineKeyboardButton(text="Подключить GitHub", url=install_url(app.creds.slug, token))]))


@router.message(Command("pet"), F.chat.type.in_(GROUPS))
async def group_pet(message: Message, ctx):
    unblock(ctx, message.chat.id)
    text, markup, avatar = pet_card(ctx, message.chat.id)
    if avatar is None:
        await message.answer(text, reply_markup=markup)
        return
    await ctx.avatars.send(message.bot, message.chat.id, avatar, text, markup)


async def ask_agent(message: Message, ctx, question: str, incident_id: int | None = None) -> None:
    chat = ctx.db.one("SELECT * FROM chat WHERE chat_id = ? AND status = 'active'", message.chat.id)
    if chat is None:
        await message.reply("Сначала подключите GitHub: /connect")
    elif not question.strip():
        await message.reply("Напишите вопрос после команды, например: /ask что упало в последней сборке?")
    else:
        await message.reply(await qa.answer(ctx, chat, message.from_user.id, question, incident_id))


def incident_of(ctx, message: Message) -> int | None:
    """Инцидент, на сообщение которого ответили: вопрос «а почему так?» понятен без номера."""
    target = message.reply_to_message
    row = target and ctx.db.one("SELECT id FROM incident WHERE chat_id = ? AND tg_message_id = ?", message.chat.id,
                                target.message_id)
    return row["id"] if row else None


@router.message(Command("ask"), F.chat.type.in_(GROUPS))
async def group_ask(message: Message, command: CommandObject, ctx):
    await ask_agent(message, ctx, command.args or "", incident_of(ctx, message))


def replies_to_bot(message: Message) -> bool:
    target = message.reply_to_message
    return target is not None and target.from_user is not None and target.from_user.id == message.bot.id


@router.message(F.chat.type.in_(GROUPS), F.text, ~F.text.startswith("/"), F.func(replies_to_bot))
async def reply_to_bot(message: Message, ctx):
    await ask_agent(message, ctx, message.text, incident_of(ctx, message))


@router.message(Command("digest"), F.chat.type.in_(GROUPS))
async def group_digest(message: Message, ctx):
    if not await is_admin(message, message.chat.id, message.from_user.id):
        await message.reply("Сводку по запросу присылает администратор группы. Утром она приходит сама.")
        return
    chat = ctx.db.one("SELECT * FROM chat WHERE chat_id = ? AND status = 'active'", message.chat.id)
    if chat is None:
        await message.reply("Сначала подключите GitHub: /connect")
        return
    now = ctx.clock.now()
    key = f"digest_asked:{chat['chat_id']}"
    last = parse(ctx.db.meta(key)) if ctx.db.meta(key) else None  # в базе: перезапуск не обнуляет паузу
    if last is not None and now - last < DIGEST_COOLDOWN:
        await message.reply("Только что присылал сводку, она выше. Подождите несколько минут.")
        return
    ctx.db.set_meta(key, iso(now))
    await send_digest(ctx, chat)


@router.message(Command("deep"), F.chat.type.in_(GROUPS))
async def group_deep(message: Message, command: CommandObject, ctx):
    if not await is_admin(message, message.chat.id, message.from_user.id):
        await message.reply("Менять режим разбора может только администратор группы.")
        return
    chat = ctx.db.one("SELECT llm_mode FROM chat WHERE chat_id = ? AND status = 'active'", message.chat.id)
    if chat is None:
        await message.reply("Сначала подключите GitHub: /connect")
        return
    arg = (command.args or "").strip().lower()
    if arg not in ("on", "off"):
        state = "включён" if chat["llm_mode"] == "full" else "выключен"
        await message.reply(f"Разбор с ИИ {state}. Включить: /deep on, выключить: /deep off.")
        return
    with ctx.db.tx() as c:
        c.execute("UPDATE chat SET llm_mode = ? WHERE chat_id = ?", ("full" if arg == "on" else "template",
                                                                     message.chat.id))
    if arg == "on":
        await message.reply("Включил разбор с ИИ. Фрагменты логов и диффов (секреты вырезаются) уходят в Claude "
                            "от Anthropic. Выключить: /deep off.")
    else:
        await message.reply("Выключил ИИ. Разборы будут по шаблону, логи и код никуда не уходят.")


@router.message(Command("demo"), F.chat.type.in_(GROUPS))
async def group_demo(message: Message, command: CommandObject, ctx):
    if not await is_admin(message, message.chat.id, message.from_user.id):
        await message.reply("Сделать чат демо-чатом может только администратор группы.")
        return
    try:
        demo.check_code(ctx, message.from_user.id, (command.args or "").strip())
        ensure_chat(ctx, message.chat.id, message.from_user.id)
        text = await demo.setup(ctx, message.chat.id)
    except SetupError as exc:
        await message.reply(html.escape(str(exc)))
        return
    except (GitHubError, httpx.HTTPError):
        log.exception("demo setup failed")
        text = "GitHub сейчас не отвечает. Попробуйте через минуту."
    await message.reply(text)


async def run_sim(ctx, chat_id: int, action: str) -> tuple[str, bool]:
    """Ответ человеку и «удалось ли» для /break, /fix и кнопок симулятора."""
    try:
        return await ctx.sim.manual(chat_id, action), True
    except Refused as exc:
        return str(exc), False


@router.message(Command("break"), F.chat.type.in_(GROUPS))
async def group_break(message: Message, ctx):
    await message.reply((await run_sim(ctx, message.chat.id, "break"))[0])


@router.message(Command("fix"), F.chat.type.in_(GROUPS))
async def group_fix(message: Message, ctx):
    await message.reply((await run_sim(ctx, message.chat.id, "fix"))[0])


@router.callback_query(F.data.in_({"sim:break", "sim:fix"}))
async def sim_button(cb: CallbackQuery, ctx):
    text, ok = await run_sim(ctx, cb.message.chat.id, cb.data.removeprefix("sim:"))
    try:
        await cb.answer(re.sub(r"<[^>]+>", "", html.unescape(text))[:190], show_alert=not ok)
    except TelegramBadRequest:  # кнопку нажали давно, Telegram уже не принимает ответ: коммит при этом сделан
        log.warning("button answer expired", exc_info=True)


@router.message(Command("sim"), F.chat.type.in_(GROUPS))
async def group_sim(message: Message, command: CommandObject, ctx):
    if not await is_admin(message, message.chat.id, message.from_user.id):
        await message.reply("Симулятор переключает только администратор группы.")
        return
    state = ctx.sim.row(message.chat.id)
    arg = (command.args or "").strip().lower()
    if state is None:
        await message.reply("Это не демо-чат. Сделать его демо-чатом: /demo код.")
    elif arg in ("on", "off"):
        ctx.sim.set_enabled(message.chat.id, arg == "on")
        await message.reply("Симулятор включён." if arg == "on" else "Симулятор выключен: коммитов не будет, "
                            "кнопки и /break с /fix тоже молчат.")
    else:
        status = "на паузе после ошибок" if state["paused"] else "включён" if state["enabled"] else "выключен"
        await message.reply(f"Симулятор {status}. Переключить: /sim on или /sim off.")


INCIDENT_BUTTON = re.compile(r"^inc:(log|fix|flaky):(\d{1,12})$")


@router.callback_query(F.data.regexp(INCIDENT_BUTTON))
async def incident_button(cb: CallbackQuery, ctx):
    action, raw_id = INCIDENT_BUTTON.match(cb.data).groups()
    chat_id, iid = cb.message.chat.id, int(raw_id)
    if action == "log":
        text = ctx.incidents.log_text(iid, chat_id)
        if text is None:
            await cb.answer("Лога нет: GitHub его не отдал или он уже удалён. Загляните в прогон по кнопке.",
                            show_alert=True)
            return
        await cb.message.reply(text, link_preview_options=LinkPreviewOptions(is_disabled=True))
        await cb.answer()
        return
    done = (ctx.incidents.mark_fixing(iid, chat_id, cb.from_user.id, cb.from_user.first_name or "кто-то")
            if action == "fix" else ctx.incidents.mark_flaky(iid, chat_id))
    await cb.answer(done or "Инцидент уже закрыт", show_alert=done is None)


@router.callback_query(F.data == "badge")
async def badge_link(cb: CallbackQuery, ctx):
    chat = ctx.db.one("SELECT name, public_slug FROM chat WHERE chat_id = ? AND status = 'active'",
                      cb.message.chat.id)
    if chat is None:
        await cb.answer("Питомец не подключён", show_alert=True)
        return
    url = f"{ctx.settings.public_url}/p/{chat['public_slug']}"
    md = f"[![Кодогочи {chat['name']}]({url}/badge.svg)]({url})"
    await cb.message.answer("Вставьте строку в README.md репозитория:\n<code>" + html.escape(md) + "</code>")
    await cb.answer()


@router.message(Command("name"), F.chat.type.in_(GROUPS))
async def group_name(message: Message, command: CommandObject, ctx):
    if not await is_admin(message, message.chat.id, message.from_user.id):
        await message.reply("Назвать питомца может только администратор группы.")
        return
    name = (command.args or "").strip()
    if not 1 <= len(name) <= 32 or "\n" in name:
        await message.reply("Имя от 1 до 32 символов в одну строку. Пример: /name Бублик")
        return
    with ctx.db.tx() as c:
        updated = c.execute("UPDATE chat SET name = ? WHERE chat_id = ? AND status = 'active'",
                            (name, message.chat.id)).rowcount
    await message.reply(f"Теперь меня зовут {html.escape(name)}." if updated else "Сначала подключите GitHub: /connect")


@router.message(Command("tz"), F.chat.type.in_(GROUPS))
async def group_tz(message: Message, command: CommandObject, ctx):
    if not await is_admin(message, message.chat.id, message.from_user.id):
        await message.reply("Часовой пояс меняет только администратор группы.")
        return
    zone = (command.args or "").strip()
    try:
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError):
        await message.reply("Не знаю такого пояса. Пример: /tz Asia/Novosibirsk")
        return
    with ctx.db.tx() as c:
        updated = c.execute("UPDATE chat SET tz = ? WHERE chat_id = ? AND status = 'active'",
                            (zone, message.chat.id)).rowcount
    await message.reply(f"Часовой пояс: {html.escape(zone)}." if updated else "Сначала подключите GitHub: /connect")


@router.message(Command("me"), F.chat.type.in_(GROUPS))
async def group_me(message: Message, command: CommandObject, ctx):
    unblock(ctx, message.chat.id)
    chat_id, user = message.chat.id, message.from_user
    if ctx.db.one("SELECT 1 FROM chat WHERE chat_id = ? AND status = 'active'", chat_id) is None:
        await message.reply("Сначала подключите GitHub: /connect")
        return
    login = (command.args or "").strip().lstrip("@")
    if not login:
        m = ctx.db.one("SELECT github_login_norm FROM member WHERE chat_id = ? AND tg_user_id = ?", chat_id, user.id)
        await message.reply(f"Ваш логин GitHub: {html.escape(m['github_login_norm'])}" if m
                            else "Напишите свой логин GitHub: /me octocat")
        return
    if not LOGIN_RE.match(login):
        await message.reply("Это не похоже на логин GitHub. Пример: /me octocat")
        return
    alias = (user.first_name or login)[:32]
    try:
        with ctx.db.tx() as c:
            c.execute("INSERT INTO member (chat_id, tg_user_id, github_login_norm, alias) VALUES (?, ?, ?, ?)"
                      " ON CONFLICT (chat_id, tg_user_id) DO UPDATE SET github_login_norm = excluded.github_login_norm,"
                      " alias = excluded.alias", (chat_id, user.id, login.lower(), alias))
    except sqlite3.IntegrityError:  # логин уже привязал другой участник
        await message.reply("Этот логин уже привязал другой участник чата.")
        return
    await message.reply(
        f"Запомнил: {html.escape(login)} — это {html.escape(alias)}. Теперь питомец будет звать вас по имени.\n"
        "Показывать ваше имя на публичной странице в списке «Кто чинил»?",
        reply_markup=kb([InlineKeyboardButton(text="Показать на странице", callback_data=f"optin:{user.id}:1"),
                         InlineKeyboardButton(text="Скрыть", callback_data=f"optin:{user.id}:0")]))


@router.message(Command("unme"), F.chat.type.in_(GROUPS))
async def group_unme(message: Message, command: CommandObject, ctx):
    """Логин мог занять не тот человек: администратор освобождает его, владелец потом привязывает сам."""
    if not await is_admin(message, message.chat.id, message.from_user.id):
        await message.reply("Освободить логин может только администратор группы.")
        return
    login = (command.args or "").strip().lstrip("@").lower()
    if not LOGIN_RE.match(login):
        await message.reply("Напишите логин GitHub, который надо освободить: /unme octocat")
        return
    with ctx.db.tx() as c:
        freed = c.execute("DELETE FROM member WHERE chat_id = ? AND github_login_norm = ?",
                          (message.chat.id, login)).rowcount
    await message.reply(f"Логин {html.escape(login)} свободен, его можно снова привязать через /me." if freed
                        else f"Логин {html.escape(login)} в этом чате никто не привязывал.")


@router.callback_query(F.data.startswith("optin:"))
async def optin(cb: CallbackQuery, ctx):
    _, user_id, value = cb.data.split(":")
    if int(user_id) != cb.from_user.id:
        await cb.answer("Эта кнопка для другого участника", show_alert=True)
        return
    with ctx.db.tx() as c:
        c.execute("UPDATE member SET public_opt_in = ? WHERE chat_id = ? AND tg_user_id = ?",
                  (int(value), cb.message.chat.id, cb.from_user.id))
    await cb.message.edit_reply_markup(reply_markup=None)
    await cb.answer("Покажу на странице" if value == "1" else "Не буду показывать")


@router.message(Command("disable"), F.chat.type.in_(GROUPS))
async def group_disable(message: Message, ctx):
    if not await is_admin(message, message.chat.id, message.from_user.id):
        await message.reply("Отключить питомца может только администратор группы.")
        return
    await message.reply("Отключить питомца? Сообщения прекратятся, страница и бейдж закроются, "
                        "данные удалятся через 30 дней.",
                        reply_markup=kb([InlineKeyboardButton(text="Отключить", callback_data="disable:yes"),
                                         InlineKeyboardButton(text="Отмена", callback_data="disable:no")]))


@router.callback_query(F.data.startswith("disable:"))
async def disable_confirm(cb: CallbackQuery, ctx):
    if not await is_admin(cb, cb.message.chat.id, cb.from_user.id):
        await cb.answer("Только для администратора", show_alert=True)
        return
    await cb.message.edit_reply_markup(reply_markup=None)
    if cb.data == "disable:no":
        await cb.answer("Оставляем питомца")
        return
    disable_chat(ctx, cb.message.chat.id)
    await cb.message.answer("Питомец отключён. Чтобы вернуть его, вызовите /connect.")
    await cb.answer()


def disable_chat(ctx, chat_id: int) -> None:
    now = ctx.clock.now()
    with ctx.db.tx() as c:
        c.execute("UPDATE chat SET status = 'disabled', disabled_at = ? WHERE chat_id = ?", (iso(now), chat_id))
        c.execute("UPDATE notification SET status = 'dropped' WHERE chat_id = ? AND status = 'pending'", (chat_id,))


@router.message(F.migrate_to_chat_id)
async def migrated(message: Message, ctx):
    with ctx.db.tx() as c:
        migrate_chat(c, message.chat.id, message.migrate_to_chat_id)
    log.info("chat migrated to supergroup")


@router.my_chat_member()
async def membership(update: ChatMemberUpdated, ctx):
    if update.chat.type not in GROUPS:
        return
    if update.new_chat_member.status in {ChatMemberStatus.LEFT, ChatMemberStatus.KICKED}:
        if ctx.db.one("SELECT 1 FROM chat WHERE chat_id = ? AND status = 'active'", update.chat.id):
            disable_chat(ctx, update.chat.id)
    else:
        unblock(ctx, update.chat.id)


# ---------- личный чат ----------

@router.message(CommandStart(), F.chat.type == ChatType.PRIVATE)
async def private_hello(message: Message):
    await message.answer("Я Кодогочи — питомец команды, который болеет от проблем репозитория GitHub. 🐣\n\n"
                         "1. Добавьте меня в групповой чат команды.\n"
                         "2. Администратор группы пишет там /connect и нажимает кнопку.\n"
                         "3. В GitHub выбирает репозитории, и я начинаю за ними следить.")


@router.message(Command("pet"), F.chat.type == ChatType.PRIVATE)
async def private_pet(message: Message):
    await message.answer("Питомец живёт в чате команды — вызовите /pet там.")
