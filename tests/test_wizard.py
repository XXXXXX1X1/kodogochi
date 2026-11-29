import asyncio
import html
import re
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

from aiogram import Bot
from aiogram.filters import CommandStart
from aiogram.types import BotFullInfo, Chat, Message, MessageEntity

from kodogochi import bot as B

from .test_install import NEW_CHAT, NEW_INST, NEW_REPO, fresh_installation

FORBIDDEN = "—–«»“”„‘’…• "


class GroupMsg:
    def __init__(self, ctx, chat_id=NEW_CHAT, user_id=7, title="Команда ИИ-27"):
        self.chat = SimpleNamespace(id=chat_id, title=title)
        self.from_user = SimpleNamespace(id=user_id, first_name="Аня")
        self.bot = ctx.bot
        self.replies = []

    async def reply(self, text, **kwargs):
        self.replies.append(text)


def start_in_group(ctx, payload, **kw):
    msg = GroupMsg(ctx, **kw)
    asyncio.run(B.group_start(msg, SimpleNamespace(args=payload), ctx))
    return msg


def new_session(client, name=None):
    sid = client.get("/start?new=1", follow_redirects=False).headers["location"].removeprefix("/setup/")
    if name:
        client.post(f"/setup/{sid}/name", content=f"name={name}", follow_redirects=False)
    return sid


def status(client, sid):
    return client.get(f"/setup/{sid}/status").json()


def bound_session(client, ctx, name="Бублик", **kw):
    sid = new_session(client, name)
    start_in_group(ctx, sid, **kw)
    return sid


def install_from_wizard(client, ctx, gh, sid):
    location = client.get(f"/setup/{sid}/github", follow_redirects=False).headers["location"]
    state = parse_qs(urlparse(location).query)["state"][0]
    fresh_installation(gh)
    return client.get("/gh/setup", params={"installation_id": str(NEW_INST), "state": state}, follow_redirects=False)


def full_session(client, ctx, gh):
    sid = bound_session(client, ctx)
    install_from_wizard(client, ctx, gh, sid)
    return sid


def photos(ctx):
    return [h for h in ctx.bot.history if h[0] == "send_photo"]


def prose(page: str) -> str:
    page = re.sub(r"<(script|style)\b.*?</\1>", "", page, flags=re.S)
    return html.unescape(re.sub(r"<[^>]+>", " ", page))


# ---------- сквозной путь ----------

def test_full_happy_path(client, ctx, gh):
    ctx.bot_username = "kodobot"
    r = client.get("/start", follow_redirects=False)
    assert r.status_code == 303
    sid = r.headers["location"].removeprefix("/setup/")
    assert re.fullmatch(r"[A-Za-z0-9_-]{32}", sid)
    assert status(client, sid)["step"] == 1

    client.post(f"/setup/{sid}/name", content="name=Бублик")
    assert status(client, sid)["step"] == 2
    page = client.get(f"/setup/{sid}").text
    assert f"https://t.me/kodobot?startgroup={sid}" in page and f"/start {sid}" in page

    msg = start_in_group(ctx, sid)
    assert msg.replies == ["Привет! Я Бублик. Вернись на сайт: остался один шаг, подключить GitHub."]
    row = ctx.db.one("SELECT name, status FROM chat WHERE chat_id = ?", NEW_CHAT)
    assert (row["name"], row["status"]) == ("Бублик", "active")
    st = status(client, sid)
    assert st["step"] == 3 and st["group_title"] == "Команда ИИ-27"
    assert "Подключить GitHub" in client.get(f"/setup/{sid}").text

    r = install_from_wizard(client, ctx, gh, sid)
    assert r.status_code == 303 and r.headers["location"] == f"/setup/{sid}"
    st = status(client, sid)
    assert st["step"] == 4 and st["repos"] == ["team/web"]
    page = client.get(f"/setup/{sid}").text
    assert "team/web (только чтение)" in page and "Команда ИИ-27" in page

    r = client.post(f"/setup/{sid}/greet", follow_redirects=False)
    assert r.status_code == 303
    (_, _, caption, avatar), = photos(ctx)
    slug = ctx.db.one("SELECT public_slug FROM chat WHERE chat_id = ?", NEW_CHAT)["public_slug"]
    assert avatar == "happy" and "Бублик" in caption and f"{ctx.settings.public_url}/p/{slug}" in caption
    assert all(cmd in caption for cmd in ("/pet", "/ask", "/help"))

    before = len(photos(ctx))
    client.post(f"/setup/{sid}/example")
    cards = photos(ctx)[before:]
    assert len(cards) == 2
    for _, _, text, _ in cards:
        assert text.startswith("<i>Пример: так выглядит разбор настоящей поломки") and len(text) <= 1024
    assert "Аня Смирнова" in cards[0][2] and "216.00" in cards[0][2]
    assert "выздоровел" in cards[1][2]
    assert ctx.bot.posted[cards[0][1]]["markup"] is None  # кнопки примера вели бы к настоящим инцидентам
    assert f"/p/{slug}" in client.get(f"/setup/{sid}").text


def test_github_step_is_honest_when_app_missing(client, ctx):
    ctx.apps.clear()
    sid = bound_session(client, ctx)
    page = client.get(f"/setup/{sid}").text
    assert "Сервис ещё настраивается" in page and f"/setup/{sid}/github" not in page
    assert client.get(f"/setup/{sid}/github", follow_redirects=False).headers["location"] == f"/setup/{sid}"
    assert ctx.db.one("SELECT 1 FROM install_state") is None


def test_gh_setup_without_wizard_still_renders_done_page(client, ctx, gh):
    from .test_install import connect, setup, state_from
    token = state_from(connect(ctx))
    fresh_installation(gh)
    assert "Готово" in setup(client, state=token).text


# ---------- группа ----------

def test_non_admin_cannot_bind_and_step_shows_hint(client, ctx):
    sid = new_session(client, "Бублик")
    msg = start_in_group(ctx, sid, user_id=999)
    assert "администратор" in msg.replies[0]
    assert ctx.db.one("SELECT 1 FROM chat WHERE chat_id = ?", NEW_CHAT) is None
    st = status(client, sid)
    assert st["step"] == 2 and "не администратор" in st["hint"]
    assert "не администратор" in client.get(f"/setup/{sid}").text
    start_in_group(ctx, sid)  # потом пришёл админ
    assert status(client, sid)["step"] == 3 and status(client, sid)["hint"] is None


def test_session_binds_only_one_chat(client, ctx):
    sid = bound_session(client, ctx)
    msg = start_in_group(ctx, sid, chat_id=-4004)
    assert "другой группе" in msg.replies[0]
    assert ctx.db.one("SELECT 1 FROM chat WHERE chat_id = -4004") is None
    assert start_in_group(ctx, sid).replies[0].startswith("Привет!")  # та же группа: повтор безвреден


def test_unknown_payload_keeps_old_group_start(ctx):
    for payload in (None, "start", "no-such-session"):
        assert "Я Кодогочи" in start_in_group(ctx, payload).replies[0]
    assert ctx.db.one("SELECT 1 FROM chat WHERE chat_id = ?", NEW_CHAT) is None


def test_expired_session_cannot_bind(client, ctx):
    sid = new_session(client, "Бублик")
    ctx.clock.advance(hours=25)
    assert "Я Кодогочи" in start_in_group(ctx, sid).replies[0]
    assert ctx.db.one("SELECT chat_id FROM setup_session WHERE sid = ?", sid)["chat_id"] is None


def test_payload_survives_bot_mention(ctx, client):
    sid = new_session(client, "Бублик")
    bot = Bot("123456:ABCDEF")
    bot._me = BotFullInfo.model_construct(id=1, is_bot=True, first_name="k", username="kodobot", active_usernames=None)
    text = f"/start@kodobot {sid}"
    message = Message(message_id=1, date=datetime(2026, 11, 23, tzinfo=timezone.utc),
                      chat=Chat(id=NEW_CHAT, type="supergroup", title="Команда"), text=text,
                      entities=[MessageEntity(type="bot_command", offset=0, length=len("/start@kodobot"))])
    found = asyncio.run(CommandStart()(message, bot))
    assert found["command"].args == sid
    start_in_group(ctx, found["command"].args)
    assert status(client, sid)["step"] == 3


# ---------- страницы ----------

def test_unknown_and_expired_sid_give_friendly_404(client, ctx):
    for path in ("/setup/nope", "/setup/" + "x" * 200):
        r = client.get(path)
        assert r.status_code == 404 and 'href="/start?new=1"' in r.text
    sid = new_session(client)
    ctx.clock.advance(hours=25)
    r = client.get(f"/setup/{sid}")
    assert r.status_code == 404 and "Начать заново" in r.text
    assert client.get(f"/setup/{sid}/status").status_code == 404
    assert client.post(f"/setup/{sid}/greet", follow_redirects=False).status_code == 404


def test_name_is_validated_and_locked_after_binding(client, ctx):
    sid = new_session(client)
    for bad in ("", "x" * 33, "%20%20"):
        client.post(f"/setup/{sid}/name", content=f"name={bad}")
    assert status(client, sid)["name"] is None
    client.post(f"/setup/{sid}/name", content="name=%20Бублик%20")
    assert status(client, sid)["name"] == "Бублик"
    start_in_group(ctx, sid)
    client.post(f"/setup/{sid}/name", content="name=Другой")
    assert status(client, sid)["name"] == "Бублик"


def test_buttons_do_nothing_before_group_is_bound(client, ctx):
    sid = new_session(client, "Бублик")
    client.post(f"/setup/{sid}/greet")
    client.post(f"/setup/{sid}/example")
    assert ctx.bot.history == [] and ctx.db.one("SELECT greet_count FROM setup_session")["greet_count"] == 0


def test_greet_and_example_are_limited_to_three(client, ctx, gh):
    sid = full_session(client, ctx, gh)
    for _ in range(5):
        client.post(f"/setup/{sid}/greet")
    assert len(photos(ctx)) == 3 and status(client, sid)["greet_left"] == 0
    r = client.post(f"/setup/{sid}/greet", follow_redirects=False)
    assert "note=limit" in r.headers["location"]
    for _ in range(4):
        client.post(f"/setup/{sid}/example")
    assert len(photos(ctx)) == 3 + 3 * 2 and status(client, sid)["example_left"] == 0
    assert "disabled" in client.get(f"/setup/{sid}").text


def test_telegram_failure_is_reported_not_raised(client, ctx, gh):
    from aiogram.exceptions import TelegramForbiddenError
    from aiogram.methods import SendPhoto
    sid = full_session(client, ctx, gh)
    ctx.bot.fail["send_photo"] = TelegramForbiddenError(SendPhoto(chat_id=1, photo="x"), "kicked")
    r = client.post(f"/setup/{sid}/greet", follow_redirects=False)
    assert r.status_code == 303 and "note=failed" in r.headers["location"]


def test_wizard_pages_use_only_keyboard_characters(client, ctx, gh):
    ctx.bot_username = "kodobot"
    pages = [client.get("/setup/nope").text]
    sid = new_session(client)
    pages.append(client.get(f"/setup/{sid}").text)
    client.post(f"/setup/{sid}/name", content="name=Бублик")
    pages.append(client.get(f"/setup/{sid}").text)
    start_in_group(ctx, sid, user_id=999)
    pages.append(client.get(f"/setup/{sid}").text)
    start_in_group(ctx, sid)
    pages.append(client.get(f"/setup/{sid}").text)
    ctx.apps.clear()
    pages.append(client.get(f"/setup/{sid}").text)
    ctx.load_apps()
    install_from_wizard(client, ctx, gh, sid)
    pages.append(client.get(f"/setup/{sid}").text)
    for page in pages + [client.get("/").text]:
        text = prose(page)
        assert not [ch for ch in text if ch in FORBIDDEN]
    assert "Не получается?" in pages[3] and "Not " not in pages[1]


def test_wizard_page_is_not_cached_and_hides_referrer(client):
    sid = new_session(client)
    r = client.get(f"/setup/{sid}")
    assert r.headers["cache-control"] == "no-store" and r.headers["referrer-policy"] == "no-referrer"


# ---------- главная ----------

def test_landing_has_two_big_actions_and_connect_as_alternative(client, ctx):
    page = client.get("/").text
    assert 'href="/start"' in page and "Завести питомца" in page and "Посмотреть демо-группу" not in page
    assert "Уже есть бот в группе? Напиши там <code>/connect</code>" in page
    ctx.settings = replace(ctx.settings, demo_group_url="https://t.me/+demo")
    page = client.get("/").text
    assert 'href="https://t.me/+demo"' in page and "Посмотреть демо-группу" in page
    assert "Администратор группы пишет" not in page


def test_start_is_throttled_per_address(client):
    codes = [client.get("/start?new=1", follow_redirects=False).status_code for _ in range(22)]
    assert codes[:20] == [303] * 20 and codes[20:] == [429, 429]


def test_start_again_in_same_browser_resumes_unfinished_wizard(client, ctx):
    first = client.get("/start", follow_redirects=False).headers["location"]
    assert client.get("/start", follow_redirects=False).headers["location"] == first
    assert client.get("/start?new=1", follow_redirects=False).headers["location"] != first


def test_wizard_page_has_no_header_button_that_restarts(client, ctx):
    sid = new_session(client)
    assert 'href="/start">Завести питомца' not in client.get(f"/setup/{sid}").text
