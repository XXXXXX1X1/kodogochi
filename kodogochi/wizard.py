"""Мастер подключения на сайте: имя, бот в группу, GitHub, проверка.

sid из ссылки служит ключом доступа к сессии, поэтому его нельзя писать в журнал. Группу к сессии привязывает
только администратор (см. bot.group_start), а GitHub идёт через обычный одноразовый state из install.py.
"""
from __future__ import annotations

import html
import re
import secrets
from datetime import timedelta
from urllib.parse import parse_qs

from aiogram.exceptions import TelegramAPIError
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from .clock import iso, parse
from .install import create_state, install_url, setup_throttled, token_hash
from .render import CAPTION_LIMIT, Card, Ref, View, open_card, resolved_card
from .web import page_error, templates

router = APIRouter()

SESSION_TTL = timedelta(hours=24)
SID_RE = re.compile(r"^[\w-]{1,64}$")
COOKIE = "kg_setup"
BUTTON_LIMIT = 3  # приветствий и примеров на сессию
NO_STORE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
EXAMPLE_NOTE = "<i>Пример: так выглядит разбор настоящей поломки.</i>"
HINTS = {"not_admin": "Бота добавил не администратор группы. Попроси админа добавить его по кнопке выше."}
NOTES = {"greet": "Приветствие отправлено в группу.", "example": "Пример отправлен в группу.",
         "limit": "Эта кнопка уже нажата 3 раза, хватит спамить группу.",
         "failed": "Telegram не принял сообщение. Проверь, что бот всё ещё в группе.",
         "bad_name": "Имя должно быть от 1 до 32 символов в одну строку.",
         "locked": "Имя уже нельзя менять: группа подключена. Переименовать можно командой /name в группе."}


def create_session(ctx) -> str:
    sid = secrets.token_urlsafe(24)  # 32 символа из [A-Za-z0-9_-]: влезает в start-параметр Telegram (до 64)
    now = ctx.clock.now()
    with ctx.db.tx() as c:
        c.execute("INSERT INTO setup_session (sid, created_at, expires_at) VALUES (?, ?, ?)",
                  (sid, iso(now), iso(now + SESSION_TTL)))
    return sid


def find_session(ctx, sid: str):
    """Живая сессия или None: неизвестная, просроченная и неправильная по виду одинаково."""
    if not SID_RE.match(sid):
        return None
    row = ctx.db.one("SELECT * FROM setup_session WHERE sid = ?", sid)
    return row if row is not None and parse(row["expires_at"]) > ctx.clock.now() else None


def attach_chat(ctx, sid: str, chat_id: int, title: str | None, tg_user_id: int, name: str | None) -> None:
    from .bot import DEFAULT_NAME  # bot импортирует этот модуль, поэтому импорт здесь
    with ctx.db.tx() as c:
        if name:  # только новому питомцу: живого в уже подключённой группе мастер не переименовывает
            c.execute("UPDATE chat SET name = ? WHERE chat_id = ? AND name = ?", (name, chat_id, DEFAULT_NAME))
        c.execute("UPDATE setup_session SET chat_id = ?, chat_title = ?, tg_user_id = ?, hint = NULL WHERE sid = ?",
                  (chat_id, title, tg_user_id, sid))


def note_not_admin(ctx, sid: str) -> None:
    with ctx.db.tx() as c:
        c.execute("UPDATE setup_session SET hint = 'not_admin' WHERE sid = ?", (sid,))


def snapshot(ctx, s) -> dict:
    chat = ctx.db.one("SELECT name, public_slug FROM chat WHERE chat_id = ? AND status = 'active'",
                      s["chat_id"]) if s["chat_id"] is not None else None
    repos = [f"{r['owner']}/{r['name']}" for r in ctx.db.all(
        "SELECT owner, name FROM repo WHERE chat_id = ? ORDER BY owner, name", s["chat_id"])] if chat else []
    step = 1 if not s["name"] else 2 if chat is None else 3 if not repos else 4
    snap = {"step": step, "name": s["name"], "pet_name": chat["name"] if chat else s["name"], "group_title": s["chat_title"] if chat else None, "repos": repos,
            "hint": HINTS.get(s["hint"]) if step == 2 else None, "app_ready": ctx.main_app is not None,
            "bot_username": ctx.bot_username, "greet_left": BUTTON_LIMIT - s["greet_count"],
            "example_left": BUTTON_LIMIT - s["example_count"],
            "pet_url": f"{ctx.settings.public_url}/p/{chat['public_slug']}" if chat else None}
    snap["sig"] = "|".join(str(snap[k]) for k in ("step", "hint", "repos", "greet_left", "example_left"))
    return snap


def _not_found(request: Request):
    return templates.TemplateResponse(request, "setup_wizard.html", {"expired": True}, status_code=404,
                                      headers=NO_STORE)


def _back(sid: str, note: str | None = None) -> RedirectResponse:
    suffix = f"?note={note}" if note else ""
    anchor = "#check" if note in ("greet", "example", "limit", "failed") else ""
    return RedirectResponse(f"/setup/{sid}{suffix}{anchor}", status_code=303, headers=NO_STORE)


# ---------- страницы ----------

@router.get("/start")
async def start(request: Request, new: str = ""):
    """Повторное «Завести питомца» в том же браузере продолжает начатый мастер: иначе человек теряет прогресс
    и путается в вкладках. Новый мастер явно: /start?new=1."""
    ctx = request.app.state.ctx
    current = find_session(ctx, request.cookies.get(COOKIE, "")) if not new else None
    if current is not None and snapshot(ctx, current)["step"] < 4:
        return RedirectResponse(f"/setup/{current['sid']}", status_code=303, headers=NO_STORE)
    if setup_throttled(ctx, "wizard:" + (request.client.host if request.client else "")):
        return page_error(request, 429, "Слишком много запросов. Подождите несколько минут.")
    sid = create_session(ctx)
    response = RedirectResponse(f"/setup/{sid}", status_code=303, headers=NO_STORE)
    response.set_cookie(COOKIE, sid, max_age=int(SESSION_TTL.total_seconds()), httponly=True, secure=request.url.scheme == "https",
                        samesite="lax", path="/")
    return response


@router.get("/setup/{sid}", response_class=HTMLResponse)
async def page(request: Request, sid: str, note: str = ""):
    ctx = request.app.state.ctx
    s = find_session(ctx, sid)
    if s is None:
        return _not_found(request)
    return templates.TemplateResponse(request, "setup_wizard.html", {
        "expired": False, "sid": sid, "s": snapshot(ctx, s), "note": NOTES.get(note)}, headers=NO_STORE)


@router.get("/setup/{sid}/status")
async def status(request: Request, sid: str):
    ctx = request.app.state.ctx
    s = find_session(ctx, sid)
    if s is None:
        return JSONResponse({"error": "expired"}, status_code=404, headers=NO_STORE)
    snap = snapshot(ctx, s)
    return JSONResponse({k: snap[k] for k in ("step", "name", "group_title", "repos", "hint", "greet_left",
                                              "example_left", "sig")}, headers=NO_STORE)


# ---------- действия ----------

@router.post("/setup/{sid}/name")
async def set_name(request: Request, sid: str):
    ctx = request.app.state.ctx
    s = find_session(ctx, sid)
    if s is None:
        return _not_found(request)
    if s["chat_id"] is not None:
        return _back(sid, "locked")
    name = parse_qs((await request.body())[:2048].decode("utf-8", "replace")).get("name", [""])[0].strip()
    if not 1 <= len(name) <= 32 or "\n" in name or "\r" in name:
        return _back(sid, "bad_name")
    with ctx.db.tx() as c:
        c.execute("UPDATE setup_session SET name = ? WHERE sid = ?", (name, sid))
    return _back(sid)


@router.get("/setup/{sid}/github")
async def github(request: Request, sid: str):
    """Свежий state под каждый заход: ссылка из страницы не протухает, пока вкладка открыта."""
    ctx = request.app.state.ctx
    s = find_session(ctx, sid)
    if s is None:
        return _not_found(request)
    if ctx.main_app is None or snapshot(ctx, s)["step"] < 3:
        return _back(sid)
    state = create_state(ctx, s["chat_id"], s["tg_user_id"])
    with ctx.db.tx() as c:
        c.execute("UPDATE setup_session SET state_hash = ? WHERE sid = ?", (token_hash(state), sid))
    return RedirectResponse(install_url(ctx.main_app.creds.slug, state), status_code=303, headers=NO_STORE)


def take_press(ctx, sid: str, column: str) -> bool:
    """Занять одно из BUTTON_LIMIT нажатий; column берётся только из кода ниже."""
    with ctx.db.tx() as c:
        return c.execute(f"UPDATE setup_session SET {column} = {column} + 1 WHERE sid = ? AND {column} < ?",
                         (sid, BUTTON_LIMIT)).rowcount == 1


def greeting(name: str, pet_url: str) -> str:
    return (f"<b>Привет! Я {html.escape(name)}.</b>\n"
            "Я питомец вашей команды и живу в этом чате.\n\n"
            "1. Слежу за сборками и PR в GitHub.\n"
            "2. Упала сборка: заболею и объясню, что сломалось и чей коммит.\n"
            "3. Починили: выздоровею и скажу, кто починил и сколько сборка простояла красной.\n\n"
            "Команды: /pet (как я), /ask вопрос (спросить про сборки и PR), /help (всё остальное).\n"
            f"Моя страница: {html.escape(pet_url)}")


def example_cards(pet: str) -> list[Card]:
    """Пример по сценарию со скидкой; строится тем же кодом, что и настоящие разборы."""
    analysis = {"headline": "Тест корзины: скидка посчитана неверно",
                "what_broke": "Тест test_total_with_discount ждал 216.00, а функция вернула 240.00: скидка не применилась.",
                "where": "tests/test_cart.py:50", "why": "Ожидали 10% скидки, получили полную цену: расчёт скидки не "
                "вызывается.", "culprit_reason": "в нём убрали вызов, который считал скидку", "confidence": "high",
                "flaky_suspected": False, "fix": "Вернуть вызов расчёта скидки в apply_discount.",
                "verify": "pytest tests/test_cart.py", "evidence": "AssertionError: assert Decimal('240.00') == "
                "Decimal('216.00')"}
    culprit = Ref("a1b2c3d4e5f6", "Аня Смирнова", "Упростили apply_discount: убрали лишний вызов", "")
    common = dict(id=0, pet=pet, repo="acme/shop", workflow="CI", branch="main", job="test", step="Run tests",
                  analysis=analysis, location="tests/test_cart.py:50", culprit=culprit)
    fix = Ref("f6e5d4c3b2a1", "Аня Смирнова", "Вернули расчёт скидки в apply_discount", "")
    return [open_card(View(**common, health=85, dead=False, attempts=1, minutes=0, error_line=analysis["evidence"])),
            resolved_card(View(**common, health=90, dead=False, attempts=1, minutes=25, fix=fix))]


async def send_cards(ctx, chat_id: int, cards: list[Card]) -> None:
    for card in cards:
        room = CAPTION_LIMIT - len(EXAMPLE_NOTE) - 2
        caption = card.caption if len(card.caption) <= room else card.caption[:room - 1].rsplit("\n", 1)[0]
        await ctx.avatars.send(ctx.bot, chat_id, card.avatar, f"{EXAMPLE_NOTE}\n\n{caption}")  # без кнопок: они ведут к настоящим инцидентам


async def press(request: Request, sid: str, kind: str):
    ctx = request.app.state.ctx
    s = find_session(ctx, sid)
    if s is None:
        return _not_found(request)
    snap = snapshot(ctx, s)
    if snap["step"] < 3 or ctx.bot is None:
        return _back(sid)
    if not take_press(ctx, sid, f"{kind}_count"):
        return _back(sid, "limit")
    try:
        if kind == "greet":
            await ctx.avatars.send(ctx.bot, s["chat_id"], "happy", greeting(snap["pet_name"], snap["pet_url"]))
        else:
            await send_cards(ctx, s["chat_id"], example_cards(snap["pet_name"]))
    except TelegramAPIError:
        return _back(sid, "failed")
    return _back(sid, kind)


@router.post("/setup/{sid}/greet")
async def greet(request: Request, sid: str):
    return await press(request, sid, "greet")


@router.post("/setup/{sid}/example")
async def example(request: Request, sid: str):
    return await press(request, sid, "example")
