"""Подключение чата к установке GitHub App: /connect, /gh/setup, /bind и события установки.

Установка привязывается к чату только по одноразовому state, который выдал админ группы, либо по коду,
который показала страница после установки. installation_id из адреса никому не верим: подтверждаем его
запросом под JWT приложения и привязываем только свежую (до 30 минут) и ещё ничью установку.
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
from fastapi.responses import HTMLResponse

from . import engine
from .clock import iso, parse
from .ghapp import installed_at
from .github import GitHubError
from .web import templates

log = logging.getLogger("kodogochi.install")
router = APIRouter()

LINK_TTL = timedelta(minutes=30)
FRESH_INSTALL = timedelta(minutes=30)
BIND_ATTEMPTS = 5
BIND_WINDOW = timedelta(minutes=10)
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
    with ctx.db.tx() as c:
        row = c.execute("SELECT chat_id FROM installation WHERE installation_id = ?", (installation_id,)).fetchone()
        if row is None:
            return
        chat_id = row["chat_id"]
        repo_ids = [r["github_repo_id"] for r in c.execute(
            "SELECT github_repo_id FROM repo WHERE installation_id = ?", (installation_id,))]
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
    with ctx.db.tx() as c:
        c.execute("UPDATE installation SET chat_id = ? WHERE installation_id = ?", (chat_id, installation_id))
        for info, prs in fresh:
            engine.add_repo(c, chat_id, installation_id, info, prs, now)
            result.added.append(info["full_name"])
        if gone:
            result.removed = [f"{known[r]['owner']}/{known[r]['name']}" for r in gone]
            engine.remove_repos(c, chat_id, gone, now)
        if fresh:
            engine.tick_team(c, chat_id, now, ctx.rules_for(_demo(c, chat_id)), notify=False)
    return result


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


def new_code(ctx, installation_id: int) -> str:
    now = ctx.clock.now()
    with ctx.db.tx() as c:
        c.execute("DELETE FROM bind_code WHERE expires_at < ?", (iso(now),))
        while True:
            code = f"{secrets.randbelow(1_000_000):06d}"
            if c.execute("SELECT 1 FROM bind_code WHERE code = ?", (code,)).fetchone() is None:
                break
        c.execute("INSERT INTO bind_code (code, installation_id, expires_at) VALUES (?, ?, ?)",
                  (code, installation_id, iso(now + LINK_TTL)))
    return code


def guess_gate(ctx, tg_user_id: int) -> list[datetime]:
    """Недавние неверные коды человека; пятый подряд не пропускаем. Общий лимит для /bind и /demo."""
    now = ctx.clock.now()
    fails = [t for t in ctx.bind_fails.get(tg_user_id, []) if now - t < BIND_WINDOW]
    if len(fails) >= BIND_ATTEMPTS:
        raise SetupError("Слишком много неверных кодов. Подождите 10 минут и попробуйте снова.")
    return fails


def note_wrong_guess(ctx, tg_user_id: int, fails: list[datetime]) -> None:
    ctx.bind_fails[tg_user_id] = [*fails, ctx.clock.now()]


async def bind_by_code(ctx, chat_id: int, tg_user_id: int, code: str) -> SyncResult:
    now = ctx.clock.now()
    fails = guess_gate(ctx, tg_user_id)
    with ctx.db.tx() as c:
        row = c.execute("SELECT * FROM bind_code WHERE code = ?", (code,)).fetchone()
        inst = None
        if row is not None and parse(row["expires_at"]) >= now:
            inst = c.execute("SELECT chat_id FROM installation WHERE installation_id = ?",
                             (row["installation_id"],)).fetchone()
        ok = inst is not None and inst["chat_id"] in (None, chat_id)
        if ok:
            c.execute("DELETE FROM bind_code WHERE code = ?", (code,))
    if not ok:
        note_wrong_guess(ctx, tg_user_id, fails)
        raise SetupError("Код не подошёл или устарел. Откройте страницу установки заново или нажмите /connect.")
    return await attach_repos(ctx, chat_id, row["installation_id"])


async def finish_setup(ctx, installation_id: int, state: str | None) -> tuple[str, str | None]:
    """Обработка /gh/setup. Возвращает ('done', None) или ('code', код)."""
    if ctx.main_app is None:
        raise SetupError("Сервис ещё не настроен.")
    inst = await confirm_installation(ctx, installation_id)
    row = ctx.db.one("SELECT chat_id FROM installation WHERE installation_id = ?", installation_id)
    if row is not None and row["chat_id"] is not None:
        # Репозитории выбрали заново («Configure» в GitHub): обновляем список и тихо сообщаем в чат.
        result = await attach_repos(ctx, row["chat_id"], installation_id)
        if result.added or result.removed:
            await ctx.say(row["chat_id"], sync_text(result))
        return "done", None
    if not is_fresh(ctx, inst):
        raise SetupError("Эта установка старше 30 минут. Удалите приложение в GitHub "
                         "(Settings → Applications) и подключите заново через /connect.")
    upsert_installation(ctx, installation_id, (inst.get("account") or {}).get("login") or "unknown", ctx.clock.now())
    st = consume_state(ctx, state) if state else None
    if st is None:
        return "code", new_code(ctx, installation_id)
    chat = ctx.db.one("SELECT status FROM chat WHERE chat_id = ?", st["chat_id"])
    if chat is None or chat["status"] != "active":
        raise SetupError("Чат уже отключён. Напишите /connect в группе ещё раз.")
    result = await attach_repos(ctx, st["chat_id"], installation_id)
    await ctx.say(st["chat_id"], sync_text(result), pet_link=True)
    return "done", None


@router.get("/gh/setup", response_class=HTMLResponse)
async def gh_setup(request: Request, installation_id: str = "", state: str = ""):
    ctx = request.app.state.ctx
    if not SETUP_ID.match(installation_id):
        return templates.TemplateResponse(request, "setup.html", {"kind": "error", "message": "Нет номера установки."},
                                          status_code=400)
    try:
        kind, code = await finish_setup(ctx, int(installation_id), state or None)
    except SetupError as exc:
        return templates.TemplateResponse(request, "setup.html", {"kind": "error", "message": str(exc)},
                                          status_code=400)
    except (GitHubError, httpx.HTTPError):
        log.exception("setup failed")
        return templates.TemplateResponse(request, "setup.html", {
            "kind": "error", "message": "GitHub сейчас не отвечает. Обновите страницу через минуту."},
            status_code=502)
    return templates.TemplateResponse(request, "setup.html", {"kind": kind, "code": code})
