"""Telegram-бот: /connect, /bind, /pet, /me, /name, /tz, /disable.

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
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from aiogram import F, Router
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (CallbackQuery, ChatMemberUpdated, InlineKeyboardButton, InlineKeyboardMarkup,
                           LinkPreviewOptions, Message)

from .art import avatar_for_view
from .clock import iso
from .db import load_open_prs, load_pet, migrate_chat
from .github import GitHubError
from .install import SetupError, bind_by_code, create_state, install_url, sync_text
from .rules import pr_waiting, view

log = logging.getLogger("kodogochi.bot")
router = Router()

DEFAULT_NAME = "Кодогочи"
LOGIN_RE = re.compile(r"^[a-z\d](?:[a-z\d]|-(?=[a-z\d])){0,38}$", re.I)
CODE_RE = re.compile(r"^\d{6}$")
VIEW_TEXT = {"dead": "умер 🪦", "sleeping": "спит 😴", "sick": "болеет 🤒", "sad": "грустит 😔", "ok": "бодр 😊"}
GROUPS = {ChatType.GROUP, ChatType.SUPERGROUP}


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
    """Подпись карточки, кнопки и имя аватара (None: рисовать нечего)."""
    chat = ctx.db.one("SELECT * FROM chat WHERE chat_id = ?", chat_id)
    if chat is None or chat["status"] == "disabled":
        return ("Питомца здесь пока нет. Администратор группы может завести его командой /connect.", None, None)
    repos = ctx.db.all("SELECT owner, name FROM repo WHERE chat_id = ? ORDER BY owner, name", chat_id)
    if not repos:
        return (f"{html.escape(chat['name'])} ещё ничего не видит: репозитории не подключены. "
                "Администратор группы может подключить их командой /connect.", None, None)
    pet = load_pet(ctx.db.conn, chat_id)
    state = view(pet)
    lines = [f"<b>{html.escape(chat['name'])}</b> · {VIEW_TEXT[state]}",
             f"Здоровье {bar(pet.health)} {pet.health}/100",
             f"Настроение {bar(pet.mood)} {pet.mood}/100"]
    incidents = ctx.db.all(
        "SELECT i.workflow_name, r.owner, r.name, i.analysis FROM incident i JOIN repo r ON r.github_repo_id = i.repo_id"
        " WHERE i.chat_id = ? AND i.status = 'open' ORDER BY i.opened_at", chat_id)
    if incidents:
        lines.append(f"Открытые инциденты: {len(incidents)}")
        for i in incidents[:3]:
            headline = json.loads(i["analysis"])["headline"] if i["analysis"] else "разбираюсь"
            lines.append(f"• {html.escape(i['owner'] + '/' + i['name'])}, {html.escape(i['workflow_name'])}: "
                         f"{html.escape(headline)}")
    elif pet.ci_state == "red":
        lines.append("Сборка красная")
    waiting = sum(1 for pr in load_open_prs(ctx.db.conn, chat_id) if pr_waiting(pr))
    if waiting:
        lines.append(f"PR без ревью: {waiting}")
    lines.append("Слежу за: " + ", ".join(html.escape(f"{r['owner']}/{r['name']}") for r in repos))
    if chat["delivery_blocked"]:
        lines.append("⚠️ Бот не смог написать в чат — проверьте его права.")
    url = f"{ctx.settings.public_url}/p/{chat['public_slug']}"
    return ("\n".join(lines), kb([InlineKeyboardButton(text="Страница", url=url),
                                 InlineKeyboardButton(text="Ссылка на бейдж", callback_data="badge")]),
            avatar_for_view(state, pet.health))


def bar(value: int, width: int = 10) -> str:
    filled = round(value / 100 * width)
    return "█" * filled + "░" * (width - filled)


def unblock(ctx, chat_id: int) -> None:
    with ctx.db.tx() as c:
        c.execute("UPDATE chat SET delivery_blocked = 0 WHERE chat_id = ? AND delivery_blocked = 1", (chat_id,))


# ---------- группа ----------

@router.message(CommandStart(), F.chat.type.in_(GROUPS))
async def group_start(message: Message, ctx):
    unblock(ctx, message.chat.id)
    await message.reply("Я Кодогочи, питомец команды. Слежу за сборками и PR в GitHub и объясняю, что сломалось. "
                        "Администратор группы подключает репозитории командой /connect.")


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
        "Ничего копировать не нужно, ссылка действует 30 минут.",
        reply_markup=kb([InlineKeyboardButton(text="Подключить GitHub", url=install_url(app.creds.slug, token))]))


@router.message(Command("bind"), F.chat.type.in_(GROUPS))
async def group_bind(message: Message, command: CommandObject, ctx):
    if not await is_admin(message, message.chat.id, message.from_user.id):
        await message.reply("Привязать установку может только администратор группы.")
        return
    code = (command.args or "").strip()
    if not CODE_RE.match(code):
        await message.reply("Напишите код со страницы установки: /bind 123456")
        return
    if ctx.main_app is None:
        await message.reply("Сервис ещё не настроен.")
        return
    ensure_chat(ctx, message.chat.id, message.from_user.id)
    try:
        result = await bind_by_code(ctx, message.chat.id, message.from_user.id, code)
    except SetupError as exc:
        await message.reply(html.escape(str(exc)))
        return
    except (GitHubError, httpx.HTTPError):
        log.exception("bind failed")
        await message.reply("GitHub сейчас не отвечает. Попробуйте через минуту.")
        return
    await message.reply(sync_text(result))


@router.message(Command("pet"), F.chat.type.in_(GROUPS))
async def group_pet(message: Message, ctx):
    unblock(ctx, message.chat.id)
    text, markup, avatar = pet_card(ctx, message.chat.id)
    if avatar is None:
        await message.answer(text, reply_markup=markup)
        return
    await ctx.avatars.send(message.bot, message.chat.id, avatar, text, markup)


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
        "Показывать ваше имя на публичной странице в списке «Кто лечил»?",
        reply_markup=kb([InlineKeyboardButton(text="Показать на странице", callback_data=f"optin:{user.id}:1"),
                         InlineKeyboardButton(text="Скрыть", callback_data=f"optin:{user.id}:0")]))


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
