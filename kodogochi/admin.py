"""Создание GitHub App владельцем: manifest-флоу. /admin?key=… и возврат с кодом на /admin/callback."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import secrets
from datetime import timedelta

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, PlainTextResponse

from .clock import iso, parse
from .demo import demo_code
from .ghapp import ROLES, convert_manifest, install_link, manifest, save_creds
from .github import GitHubError
from .web import templates

log = logging.getLogger("kodogochi.admin")
router = APIRouter()

STATE_TTL = timedelta(hours=1)  # GitHub принимает код манифеста в течение часа
CODE_RE = re.compile(r"^[\w-]{1,100}$")
TITLES = {"main": "Создать приложение Кодогочи", "demo": "Создать приложение демо-команды"}
NO_STORE = {"Cache-Control": "no-store"}


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_state(ctx, role: str) -> str:
    token = secrets.token_urlsafe(24)
    with ctx.db.tx() as c:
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


@router.get("/admin", response_class=HTMLResponse)
async def admin_page(request: Request, key: str = ""):
    ctx = request.app.state.ctx
    admin_key = ctx.settings.admin_key
    if not admin_key or not hmac.compare_digest(key.encode(), admin_key.encode()):
        return PlainTextResponse("Not found", status_code=404)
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


@router.get("/admin/callback", response_class=HTMLResponse)
async def admin_callback(request: Request, code: str = "", state: str = ""):
    ctx = request.app.state.ctx
    role = take_state(ctx, state) if state else None
    if role is None or not CODE_RE.match(code):
        return templates.TemplateResponse(request, "admin.html", {
            "error": "Ссылка устарела или уже использована. Откройте /admin заново."}, status_code=400,
            headers=NO_STORE)
    try:
        conversion = await convert_manifest(ctx.api, code)
        creds = save_creds(ctx.settings.secrets_dir, role, conversion)
    except (GitHubError, httpx.HTTPError, KeyError, OSError):
        log.exception("manifest conversion failed for role %s", role)
        return templates.TemplateResponse(request, "admin.html", {
            "error": "GitHub не отдал ключи приложения. Откройте /admin и попробуйте ещё раз."},
            status_code=502, headers=NO_STORE)
    ctx.load_apps()
    return templates.TemplateResponse(request, "admin.html", {
        "done": {"role": role, "slug": creds.slug, "install": install_link(creds.slug)},
        "demo_code": demo_code(ctx) if role == "demo" else None}, headers=NO_STORE)
