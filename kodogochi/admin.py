"""Создание GitHub App владельцем: manifest-флоу. Вход по ключу через форму (ключ не попадает в адрес и логи),
дальше сессионная кука; возврат GitHub с одноразовым кодом приходит на /admin/callback."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import secrets
from datetime import datetime, timedelta
from urllib.parse import parse_qs

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse

from .clock import iso, parse
from .demo import demo_code
from .ghapp import ROLES, convert_manifest, install_link, manifest, save_creds
from .github import GitHubError
from .web import templates

log = logging.getLogger("kodogochi.admin")
router = APIRouter()

STATE_TTL = timedelta(hours=1)  # GitHub принимает код манифеста в течение часа
SESSION_TTL = timedelta(hours=1)
SESSION_COOKIE = "kodogochi_admin"
LOGIN_ATTEMPTS = 5
LOGIN_WINDOW = timedelta(minutes=10)
CODE_RE = re.compile(r"^[\w-]{1,100}$")
TITLES = {"main": "Создать приложение Кодогочи", "demo": "Создать приложение демо-команды"}
NO_STORE = {"Cache-Control": "no-store"}


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_state(ctx, role: str) -> str:
    token = secrets.token_urlsafe(24)
    with ctx.db.tx() as c:
        c.execute("DELETE FROM manifest_state WHERE role = ? AND used_at IS NULL", (role,))  # живой только последний
        c.execute("INSERT INTO manifest_state (token_hash, role, expires_at) VALUES (?, ?, ?)",
                  (_hash(token), role, iso(ctx.clock.now() + STATE_TTL)))
    return token


def take_state(ctx, token: str) -> str | None:
    """Роль по одноразовому state; None — нет, просрочен или уже использован."""
    now = ctx.clock.now()
    with ctx.db.tx() as c:
        row = c.execute("SELECT * FROM manifest_state WHERE token_hash = ?", (_hash(token),)).fetchone()
        if row is None or row["used_at"] is not None or parse(row["expires_at"]) < now:
            return None
        c.execute("UPDATE manifest_state SET used_at = ? WHERE token_hash = ?", (iso(now), row["token_hash"]))
    return row["role"]


def _login_throttled(ctx, ip: str) -> bool:
    now = ctx.clock.now()
    fails = [t for t in ctx.admin_fails.get(ip, []) if now - t < LOGIN_WINDOW]
    ctx.admin_fails[ip] = fails
    return len(fails) >= LOGIN_ATTEMPTS


def _session_ok(ctx, request: Request) -> bool:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return False
    row = ctx.db.one("SELECT expires_at FROM admin_session WHERE token_hash = ?", _hash(token))
    return row is not None and parse(row["expires_at"]) >= ctx.clock.now()


def _login_page(request: Request, error: str | None = None, status: int = 200):
    return templates.TemplateResponse(request, "admin.html", {"login": True, "error": error}, status_code=status,
                                      headers=NO_STORE)


@router.get("/admin", response_class=HTMLResponse)
async def admin_page(request: Request):
    ctx = request.app.state.ctx
    if not ctx.settings.admin_key:
        return PlainTextResponse("Not found", status_code=404)
    if not _session_ok(ctx, request):
        return _login_page(request)
    roles = []
    for role in ROLES:
        app = ctx.apps.get(role)
        if app:
            roles.append({"role": role, "title": TITLES[role], "slug": app.creds.slug,
                          "install": install_link(app.creds.slug)})
        else:
            roles.append({"role": role, "title": TITLES[role],
                          "action": f"https://github.com/settings/apps/new?state={new_state(ctx, role)}",
                          "manifest": json.dumps(manifest(role, ctx.settings.public_url))})
    return templates.TemplateResponse(request, "admin.html", {
        "roles": roles, "demo_code": demo_code(ctx) if "demo" in ctx.apps else None}, headers=NO_STORE)


@router.post("/admin/login", response_class=HTMLResponse)
async def admin_login(request: Request):
    ctx = request.app.state.ctx
    admin_key = ctx.settings.admin_key
    if not admin_key:
        return PlainTextResponse("Not found", status_code=404)
    ip = request.client.host if request.client else ""
    if _login_throttled(ctx, ip):
        return _login_page(request, "Слишком много попыток. Подождите 10 минут.", 429)
    body = (await request.body())[:2048].decode("utf-8", "replace")
    key = parse_qs(body).get("key", [""])[0]
    if not hmac.compare_digest(key.encode(), admin_key.encode()):
        ctx.admin_fails[ip].append(ctx.clock.now())
        return _login_page(request, "Ключ не подошёл.", 401)
    token = secrets.token_urlsafe(32)
    now: datetime = ctx.clock.now()
    with ctx.db.tx() as c:
        c.execute("DELETE FROM admin_session WHERE expires_at < ?", (iso(now),))
        c.execute("INSERT INTO admin_session (token_hash, expires_at) VALUES (?, ?)",
                  (_hash(token), iso(now + SESSION_TTL)))
    response = RedirectResponse("/admin", status_code=303, headers=NO_STORE)
    response.set_cookie(SESSION_COOKIE, token, max_age=int(SESSION_TTL.total_seconds()), path="/admin", httponly=True,
                        secure=ctx.settings.public_url.startswith("https://"), samesite="lax")
    return response


@router.get("/admin/callback", response_class=HTMLResponse)
async def admin_callback(request: Request, code: str = "", state: str = ""):
    ctx = request.app.state.ctx
    role = take_state(ctx, state) if state and _session_ok(ctx, request) else None
    if role is None or not CODE_RE.match(code):
        return templates.TemplateResponse(request, "admin.html", {
            "error": "Ссылка устарела или уже использована. Откройте /admin заново."}, status_code=400,
            headers=NO_STORE)
    if role in ctx.apps:  # устаревшая вкладка не должна затереть ключи работающего приложения
        return templates.TemplateResponse(request, "admin.html", {
            "error": "Это приложение уже создано. Откройте /admin заново."}, status_code=400, headers=NO_STORE)
    try:
        conversion = await convert_manifest(ctx.api, code)
        creds = save_creds(ctx.settings.secrets_dir, role, conversion)
    except (GitHubError, httpx.HTTPError, KeyError, OSError):
        log.exception("manifest conversion failed for role %s", role)
        return templates.TemplateResponse(request, "admin.html", {
            "error": "GitHub не отдал ключи приложения. Откройте /admin и попробуйте ещё раз."},
            status_code=502, headers=NO_STORE)
    with ctx.db.tx() as c:
        c.execute("DELETE FROM manifest_state WHERE role = ?", (role,))
    ctx.load_apps()
    return templates.TemplateResponse(request, "admin.html", {
        "done": {"role": role, "slug": creds.slug, "install": install_link(creds.slug)},
        "demo_code": demo_code(ctx) if role == "demo" else None}, headers=NO_STORE)
