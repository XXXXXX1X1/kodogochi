"""Подключение чата к установке GitHub App: /connect, /gh/setup и события установки.

Установка привязывается к чату только по одноразовому state, который выдал админ группы. Без state страница
ничего не делает: код привязки анониму не выдаём. installation_id из адреса подтверждаем запросом под JWT
приложения и привязываем только свежую (до 30 минут) и ещё ничью установку.
"""
from __future__ import annotations

import hashlib
import html
import logging
import re
import secrets
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import engine
from .clock import iso, parse
from .ghapp import installed_at
from .github import GitHubError
from .web import templates

log = logging.getLogger("kodogochi.install")
router = APIRouter()

LINK_TTL = timedelta(minutes=30)
FRESH_INSTALL = timedelta(minutes=30)
GUESS_ATTEMPTS = 5
GUESS_WINDOW = timedelta(minutes=10)
SETUP_HITS = 20  # запросов к /gh/setup с одного адреса за GUESS_WINDOW
PR_IMPORT_LIMIT = 30
SETUP_ID = re.compile(r"^\d{1,12}$")


@dataclass
class SyncResult:
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)  # репозиторий уже следит другой чат


class SetupError(Exception):
    """Сообщение можно показать человеку."""


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_state(ctx, chat_id: int, tg_user_id: int) -> str:
    token = secrets.token_urlsafe(24)
    now = ctx.clock.now()
    with ctx.db.tx() as c:
        c.execute("INSERT INTO install_state (token_hash, chat_id, tg_user_id, expires_at) VALUES (?, ?, ?, ?)",
                  (token_hash(token), chat_id, tg_user_id, iso(now + LINK_TTL)))
    return token


def install_url(slug: str, state: str) -> str:
    return f"https://github.com/apps/{slug}/installations/new?state={state}"


def find_state(ctx, token: str) -> sqlite3.Row | None:
    """Действующий state без погашения. None: нет, просрочен или уже использован."""
    row = ctx.db.one("SELECT * FROM install_state WHERE token_hash = ?", token_hash(token))
    if row is None or row["used_at"] is not None or parse(row["expires_at"]) < ctx.clock.now():
        return None
    return row


def consume_state(ctx, token: str) -> sqlite3.Row | None:
    """Погасить state. None — нет, просрочен или уже использован."""
    now = ctx.clock.now()
    with ctx.db.tx() as c:
        row = c.execute("SELECT * FROM install_state WHERE token_hash = ?", (token_hash(token),)).fetchone()
        if row is None or row["used_at"] is not None or parse(row["expires_at"]) < now:
            return None
        c.execute("UPDATE install_state SET used_at = ? WHERE token_hash = ?", (iso(now), row["token_hash"]))
    return row


# ---------- установки ----------

def upsert_installation(ctx, installation_id: int, account: str, now: datetime) -> None:
    with ctx.db.tx() as c:
        c.execute("INSERT INTO installation (installation_id, account, created_at) VALUES (?, ?, ?)"
                  " ON CONFLICT (installation_id) DO UPDATE SET account = excluded.account",
                  (installation_id, account, iso(now)))


def set_suspended(ctx, installation_id: int, suspended: bool) -> None:
    with ctx.db.tx() as c:
        c.execute("UPDATE installation SET suspended = ? WHERE installation_id = ?", (int(suspended), installation_id))


async def detach_installation(ctx, installation_id: int, now: datetime) -> None:
    """Приложение удалили на GitHub: забываем установку и её репозитории."""
    row = ctx.db.one("SELECT chat_id FROM installation WHERE installation_id = ?", installation_id)
    if row is None:
        return
    chat_id = row["chat_id"]
    repo_ids = [r["github_repo_id"] for r in ctx.db.all(
        "SELECT github_repo_id FROM repo WHERE installation_id = ?", installation_id)]
    await ctx.incidents.close_unplugged(repo_ids)
    with ctx.db.tx() as c:
        if chat_id is not None:
            engine.remove_repos(c, chat_id, repo_ids, now)
        c.execute("DELETE FROM installation WHERE installation_id = ?", (installation_id,))
    ctx.main_app.forget_token(installation_id)
    if chat_id is not None:
        await ctx.say(chat_id, "GitHub App удалили из GitHub, поэтому я больше не вижу эти репозитории. "
                               "Чтобы подключить снова, напишите /connect.")


async def open_prs(ctx, token: str, owner: str, name: str) -> list[dict]:
    """Открытые PR для первичного снимка: автор, черновик, было ли уже чужое ревью."""
    base = f"/repos/{owner}/{name}"
    pulls = (await ctx.api.get(f"{base}/pulls", token, {"state": "open", "per_page": PR_IMPORT_LIMIT}))
    result = []
    for p in pulls[:PR_IMPORT_LIMIT]:
        author = p["user"]["login"]
        reviews = await ctx.api.get(f"{base}/pulls/{p['number']}/reviews", token, {"per_page": 30})
        reviewed = any(r.get("submitted_at") and (r.get("user") or {}).get("login", "").lower() != author.lower()
                       for r in reviews)
        result.append({"number": p["number"], "author": author, "draft": bool(p.get("draft")),
                       "title": " ".join(str(p.get("title") or "").split())[:100],
                       "created_at": parse(p["created_at"]), "reviewed": reviewed})
    return result


async def attach_repos(ctx, chat_id: int, installation_id: int) -> SyncResult:
    """Привести репозитории чата в соответствие с установкой: новые добавить (с тихим снимком PR), лишние убрать."""
    app = ctx.main_app
    infos = await app.repositories(installation_id)
    token = await app.installation_token(installation_id)
    now = ctx.clock.now()
    known = {r["github_repo_id"]: r for r in ctx.db.all("SELECT * FROM repo WHERE installation_id = ?", installation_id)}
    result = SyncResult()
    fresh: list[tuple[dict, list[dict]]] = []
    flipped = [(rid, bool(i.get("private"))) for i in infos if (rid := i["id"]) in known
               and bool(known[rid]["private"]) != bool(i.get("private"))]
    for info in infos:
        if info["id"] in known:
            continue
        owner = ctx.db.one("SELECT chat_id FROM repo WHERE github_repo_id = ?", info["id"])
        if owner is not None and owner["chat_id"] != chat_id:
            result.skipped.append(info["full_name"])
            continue
        try:
            prs = await open_prs(ctx, token, info["owner"]["login"], info["name"])
        except (GitHubError, httpx.HTTPError) as exc:
            log.warning("open PRs of %s not imported: %s", info["full_name"], exc)
            prs = []
        fresh.append((info, prs))
    present = {i["id"] for i in infos}
    gone = [rid for rid in known if rid not in present]
    await ctx.incidents.close_unplugged(gone)
    with ctx.db.tx() as c:
        c.execute("UPDATE installation SET chat_id = ? WHERE installation_id = ?", (chat_id, installation_id))
        for info, prs in fresh:
            engine.add_repo(c, chat_id, installation_id, info, prs, now)
            result.added.append(info["full_name"])
        for repo_id, private in flipped:
            engine.set_private(c, chat_id, repo_id, private)
        if gone:
            result.removed = [f"{known[r]['owner']}/{known[r]['name']}" for r in gone]
            engine.remove_repos(c, chat_id, gone, now)
        if fresh:
            engine.tick_team(c, chat_id, now, ctx.rules_for(_demo(c, chat_id)), notify=False)
    return result


async def refresh_visibility(ctx) -> None:
    """Раз в сутки перечитываем приватность репозиториев: вебхук repository мог потеряться."""
    app = ctx.main_app
    if app is None:
        return
    for inst in ctx.db.all("SELECT installation_id, chat_id FROM installation"
                           " WHERE chat_id IS NOT NULL AND suspended = 0"):
        try:
            infos = await app.repositories(inst["installation_id"])
        except (GitHubError, httpx.HTTPError):
            log.warning("visibility of installation %s not refreshed", inst["installation_id"], exc_info=True)
            continue
        with ctx.db.tx() as c:
            for info in infos:
                row = c.execute("SELECT private FROM repo WHERE github_repo_id = ? AND chat_id = ?",
                                (info["id"], inst["chat_id"])).fetchone()
                if row is not None and bool(row["private"]) != bool(info.get("private")):
                    engine.set_private(c, inst["chat_id"], info["id"], bool(info.get("private")))


def _demo(c: sqlite3.Connection, chat_id: int) -> bool:
    return bool(c.execute("SELECT demo FROM chat WHERE chat_id = ?", (chat_id,)).fetchone()["demo"])


def sync_text(result: SyncResult) -> str:
    lines = []
    if result.added:
        lines.append("Подключил: " + ", ".join(html.escape(n) for n in result.added)
                     + ". Теперь слежу за сборками на основной ветке и за PR. Если что-то упадёт, дам знать.")
    if result.removed:
        lines.append("Больше не слежу: " + ", ".join(html.escape(n) for n in result.removed) + ".")
    if result.skipped:
        lines.append("Пропустил, их уже ведёт другой чат: " + ", ".join(html.escape(n) for n in result.skipped) + ".")
    return "\n".join(lines) or "Список репозиториев не изменился."


# ---------- привязка ----------

async def confirm_installation(ctx, installation_id: int) -> dict:
    """installation_id из адреса подтверждаем под JWT приложения."""
    try:
        inst = await ctx.main_app.installation(installation_id)
    except GitHubError as exc:
        if exc.status == 404:
            raise SetupError("GitHub не знает такой установки. Начните заново с /connect в группе.") from exc
        raise
    return inst


def is_fresh(ctx, inst: dict) -> bool:
    return ctx.clock.now() - installed_at(inst) <= FRESH_INSTALL


def guess_gate(ctx, tg_user_id: int) -> list[datetime]:
    """Недавние неверные коды человека; пятый подряд не пропускаем (код /demo)."""
    now = ctx.clock.now()
    fails = [t for t in ctx.code_fails.get(tg_user_id, []) if now - t < GUESS_WINDOW]
    if len(fails) >= GUESS_ATTEMPTS:
        raise SetupError("Слишком много неверных кодов. Подождите 10 минут и попробуйте снова.")
    return fails


def note_wrong_guess(ctx, tg_user_id: int, fails: list[datetime]) -> None:
    ctx.code_fails[tg_user_id] = [*fails, ctx.clock.now()]


async def finish_setup(ctx, installation_id: int, state: str) -> None:
    """Обработка /gh/setup: привязывает свежую ничью установку к чату, чей админ выдал state."""
    if ctx.main_app is None:
        raise SetupError("Сервис ещё не настроен.")
    if not state or find_state(ctx, state) is None:
        raise SetupError("Ссылка устарела или открыта не из группы. Напишите /connect в группе и нажмите кнопку.")
    inst = await confirm_installation(ctx, installation_id)
    row = ctx.db.one("SELECT chat_id FROM installation WHERE installation_id = ?", installation_id)
    if row is not None and row["chat_id"] is not None:
        return  # список репозиториев обновит вебхук installation_repositories
    if not is_fresh(ctx, inst):
        raise SetupError("Эта установка старше 30 минут. Удалите приложение в GitHub "
                         "(Settings → Applications) и подключите заново через /connect.")
    st = consume_state(ctx, state)
    if st is None:
        raise SetupError("Ссылка устарела или уже использована. Напишите /connect в группе ещё раз.")
    chat = ctx.db.one("SELECT status FROM chat WHERE chat_id = ?", st["chat_id"])
    if chat is None or chat["status"] != "active":
        raise SetupError("Чат уже отключён. Напишите /connect в группе ещё раз.")
    upsert_installation(ctx, installation_id, (inst.get("account") or {}).get("login") or "unknown", ctx.clock.now())
    result = await attach_repos(ctx, st["chat_id"], installation_id)
    await ctx.say(st["chat_id"], sync_text(result), pet_link=True)


def setup_throttled(ctx, ip: str) -> bool:
    """/gh/setup открыт всем и дёргает GitHub под JWT приложения, поэтому считаем запросы с одного адреса."""
    now = ctx.clock.now()
    hits = [t for t in ctx.setup_hits.get(ip, []) if now - t < GUESS_WINDOW]
    ctx.setup_hits[ip] = [*hits, now]
    return len(hits) >= SETUP_HITS


@router.get("/gh/setup", response_class=HTMLResponse)
async def gh_setup(request: Request, installation_id: str = "", state: str = ""):
    ctx = request.app.state.ctx
    if setup_throttled(ctx, request.client.host if request.client else ""):
        return templates.TemplateResponse(request, "setup.html", {
            "kind": "error", "message": "Слишком много запросов. Подождите несколько минут."}, status_code=429)
    if not SETUP_ID.match(installation_id):
        return templates.TemplateResponse(request, "setup.html", {"kind": "error", "message": "Нет номера установки."},
                                          status_code=400)
    try:
        await finish_setup(ctx, int(installation_id), state)
    except SetupError as exc:
        return templates.TemplateResponse(request, "setup.html", {"kind": "error", "message": str(exc)},
                                          status_code=400)
    except (GitHubError, httpx.HTTPError):
        log.exception("setup failed")
        return templates.TemplateResponse(request, "setup.html", {
            "kind": "error", "message": "GitHub сейчас не отвечает. Обновите страницу через минуту."},
            status_code=502)
    wizard = ctx.db.one("SELECT sid FROM setup_session WHERE state_hash = ? AND expires_at > ?",
                        token_hash(state), iso(ctx.clock.now()))
    if wizard is not None:
        return RedirectResponse(f"/setup/{wizard['sid']}", status_code=303)
    return templates.TemplateResponse(request, "setup.html", {"kind": "done"})
