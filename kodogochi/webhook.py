"""POST /gh/app: единственный маршрут GitHub App. Подпись, лимит размера, дубли, маршрут по установке."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import secrets
import sqlite3
from datetime import datetime
from typing import Any

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from . import engine
from .clock import UTC, iso, parse
from .github import GitHubError
from .install import attach_repos, detach_installation, set_suspended, sync_text, upsert_installation

log = logging.getLogger("kodogochi.webhook")
router = APIRouter()
_background: set[asyncio.Task] = set()

MAX_BODY = 2 * 1024 * 1024
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
PR_ACTIONS = {"opened", "reopened", "closed", "ready_for_review", "converted_to_draft"}
IGNORED_RUN_EVENTS = {"pull_request", "pull_request_target"}


class InvalidPayload(ValueError):
    pass


def error(status: int, code: str, message: str, request_id: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message, "request_id": request_id}},
                        status_code=status)


def signature_ok(secret: str, body: bytes, header: str) -> bool:
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return header.isascii() and hmac.compare_digest(expected, header)


def _login(obj: Any) -> str | None:
    if isinstance(obj, dict) and isinstance(obj.get("login"), str):
        return obj["login"].lower()[:39]
    return None


def _int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidPayload("ожидалось целое число")
    return value


def parse_ts(value: Any) -> datetime:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(value, tz=UTC)
    if isinstance(value, str):
        return parse(value)
    raise InvalidPayload("неверная дата")


def _title(pr: dict) -> str:
    return " ".join(str(pr.get("title") or "").split())[:100]


def normalize(event: str, p: dict, now: datetime) -> dict | None:
    """Полезные поля события репозитория. None — тип или действие не поддерживаются."""
    try:
        if event == "push":
            ref = p["ref"]
            if not isinstance(ref, str) or not ref.startswith("refs/heads/"):
                return None  # теги не считаются правками
            after = p["after"]
            if not isinstance(after, str) or not SHA_RE.match(after):
                raise InvalidPayload("after должен быть SHA")
            pushed = p.get("repository", {}).get("pushed_at")
            return {"type": "push", "branch": ref.removeprefix("refs/heads/"),
                    "deleted": bool(p.get("deleted", False)), "after": after,
                    "pusher": _login(p.get("sender")), "at": parse_ts(pushed) if pushed else now}
        if event == "workflow_run":
            if p.get("action") != "completed":
                return None
            run = p["workflow_run"]
            if run.get("event") in IGNORED_RUN_EVENTS:
                return None
            head_sha = run["head_sha"]
            if not isinstance(head_sha, str) or not SHA_RE.match(head_sha):
                raise InvalidPayload("head_sha должен быть SHA")
            head = run.get("head_commit") or {}
            message = str(head.get("message") or "").strip()
            return {"type": "ci", "workflow_id": _int(run["workflow_id"]),
                    "workflow_name": str(run.get("name") or "CI")[:80],
                    "branch": run.get("head_branch"), "run_id": _int(run["id"]),
                    "run_number": _int(run["run_number"]), "run_attempt": _int(run.get("run_attempt", 1)),
                    "conclusion": str(run.get("conclusion") or ""), "actor": _login(run.get("actor")),
                    "head_sha": head_sha, "run_url": str(run.get("html_url") or "")[:300] or None,
                    "commit_subject": message.splitlines()[0][:200] if message else "",
                    "commit_author": str((head.get("author") or {}).get("name") or "")[:100]}
        if event == "pull_request":
            if p.get("action") not in PR_ACTIONS:
                return None
            pr = p["pull_request"]
            return {"type": "pr", "action": p["action"], "number": _int(pr["number"]),
                    "author": _login(pr["user"]) or "unknown", "draft": bool(pr.get("draft", False)),
                    "title": _title(pr), "created_at": parse_ts(pr["created_at"]),
                    "merged": bool(pr.get("merged", False)), "merger": _login(pr.get("merged_by")),
                    "body": str(pr.get("body") or "")[:2000]}
        if event == "pull_request_review":
            if p.get("action") != "submitted":
                return None
            pr, review = p["pull_request"], p["review"]
            reviewer = _login(review["user"])
            if not reviewer:
                raise InvalidPayload("нет автора ревью")
            return {"type": "review", "number": _int(pr["number"]), "reviewer": reviewer,
                    "author": _login(pr["user"]) or "unknown", "draft": bool(pr.get("draft", False)),
                    "title": _title(pr), "created_at": parse_ts(pr["created_at"])}
    except (KeyError, TypeError, AttributeError) as exc:
        raise InvalidPayload(str(exc)) from exc
    return None


PRIVATE_FIELDS = {"commit_subject", "commit_author", "title", "body"}


def minimal(ev: dict) -> str:
    """Технический след события без текста коммитов."""
    return json.dumps({k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in ev.items()
                       if k not in PRIVATE_FIELDS}, ensure_ascii=False)


def claim(c: sqlite3.Connection, delivery: str, now: datetime) -> bool:
    """Первая доставка с этим id в транзакции; повтор — False."""
    return c.execute("INSERT OR IGNORE INTO delivery (delivery_id, received_at) VALUES (?, ?)",
                     (delivery[:64], iso(now))).rowcount == 1


async def read_body(request: Request) -> bytes | None:
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > MAX_BODY:
        return None
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            return None
    return bytes(body)


@router.post("/gh/app")
async def gh_app(request: Request):
    ctx = request.app.state.ctx
    rid = "req-" + secrets.token_hex(4)
    body = await read_body(request)
    if body is None:
        return error(413, "payload_too_large", "Событие больше 2 МиБ", rid)
    app = ctx.main_app
    if app is None:
        return error(503, "not_configured", "GitHub App ещё не создано", rid)
    event = request.headers.get("x-github-event")
    delivery = request.headers.get("x-github-delivery")
    signature = request.headers.get("x-hub-signature-256")
    if not (event and delivery and signature):
        return error(400, "missing_headers", "Нужны X-GitHub-Event, X-GitHub-Delivery и X-Hub-Signature-256", rid)
    if not signature_ok(app.creds.webhook_secret, body, signature):
        log.warning("bad signature %s", rid)
        return error(401, "bad_signature", "Подпись не сходится", rid)
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return error(400, "invalid_json", "Некорректный JSON", rid)
    if not isinstance(payload, dict):
        return error(400, "invalid_json", "Ожидался JSON-объект", rid)

    now = ctx.clock.now()
    ctx.db.set_meta("last_webhook_at", iso(now))
    if ctx.db.one("SELECT 1 FROM delivery WHERE delivery_id = ?", delivery[:64]):
        return JSONResponse({"status": "duplicate"}, status_code=200)
    if event == "ping":
        return JSONResponse({"status": "pong"}, status_code=200)
    try:
        if event in ("installation", "installation_repositories"):
            return await handle_installation(ctx, event, payload, delivery, now, rid)
        if event == "repository":
            return handle_repository(ctx, payload, delivery, now)
        return handle_repo_event(ctx, event, payload, delivery, now, rid)
    except InvalidPayload as exc:
        return error(422, "invalid_payload", f"Проверьте формат события: {exc}", rid)
    except (GitHubError, httpx.HTTPError):
        log.exception("github call failed %s", rid)
        return error(502, "github_unavailable", "GitHub не ответил, повторите доставку", rid)
    except sqlite3.Error:
        log.exception("sqlite error %s", rid)
        return error(503, "unavailable", "Питомец временно недоступен", rid)


def handle_repo_event(ctx, event: str, payload: dict, delivery: str, now: datetime, rid: str) -> JSONResponse:
    ev = normalize(event, payload, now)
    if ev is None:
        return JSONResponse({"status": "ignored"}, status_code=200)
    repo_obj, inst_obj = payload.get("repository"), payload.get("installation")
    repo_id = repo_obj.get("id") if isinstance(repo_obj, dict) else None
    if not isinstance(repo_id, int):
        return error(422, "invalid_payload", "Нет repository.id", rid)
    with ctx.db.tx() as c:
        repo = c.execute("SELECT * FROM repo WHERE github_repo_id = ?", (repo_id,)).fetchone()
        chat = c.execute("SELECT * FROM chat WHERE chat_id = ?", (repo["chat_id"],)).fetchone() if repo else None
        inst_id = inst_obj.get("id") if isinstance(inst_obj, dict) else None
        if repo is None or chat["status"] != "active" or inst_id != repo["installation_id"]:
            return JSONResponse({"status": "ignored"}, status_code=200)
        if not claim(c, delivery, now):
            return JSONResponse({"status": "duplicate"}, status_code=200)
        cur = c.execute(
            "INSERT OR IGNORE INTO event (chat_id, origin, kind, source_key, occurred_at, processed_at, payload_min)"
            " VALUES (?, 'webhook', ?, ?, ?, ?, ?)",
            (chat["chat_id"], ev["type"], delivery[:64], iso(now), iso(now), minimal(ev)))
        if cur.rowcount:
            engine.process_event(c, chat, repo, cur.lastrowid, ev, now, ctx.rules_for(chat["demo"]))
    ctx.wake_notifier()
    ctx.incidents.wake()
    return JSONResponse({"status": "accepted"}, status_code=202)


def handle_repository(ctx, payload: dict, delivery: str, now: datetime) -> JSONResponse:
    repo_obj, inst_obj = payload.get("repository"), payload.get("installation")
    action = payload.get("action")
    if action not in ("publicized", "privatized") or not isinstance(repo_obj, dict) \
            or not isinstance(repo_obj.get("id"), int):
        return JSONResponse({"status": "ignored"}, status_code=200)
    with ctx.db.tx() as c:
        repo = c.execute("SELECT chat_id, installation_id FROM repo WHERE github_repo_id = ?",
                         (repo_obj["id"],)).fetchone()
        if repo is None or not isinstance(inst_obj, dict) or inst_obj.get("id") != repo["installation_id"]:
            return JSONResponse({"status": "ignored"}, status_code=200)
        if not claim(c, delivery, now):
            return JSONResponse({"status": "duplicate"}, status_code=200)
        engine.set_private(c, repo["chat_id"], repo_obj["id"], action == "privatized")
    return JSONResponse({"status": "accepted"}, status_code=202)


async def _sync_repos(ctx, chat_id: int, installation_id: int, delivery: str) -> None:
    try:
        result = await attach_repos(ctx, chat_id, installation_id)
    except (GitHubError, httpx.HTTPError, sqlite3.Error):
        log.exception("repository sync of installation %s failed", installation_id)
        with ctx.db.tx() as c:  # снимаем отметку, чтобы повторная доставка из GitHub отработала
            c.execute("DELETE FROM delivery WHERE delivery_id = ?", (delivery[:64],))
        return
    if result.added or result.removed or result.skipped:
        await ctx.say(chat_id, sync_text(result))


async def handle_installation(ctx, event: str, payload: dict, delivery: str, now: datetime,
                              rid: str) -> JSONResponse:
    inst = payload.get("installation")
    if not isinstance(inst, dict) or not isinstance(inst.get("id"), int):
        return error(422, "invalid_payload", "Нет installation.id", rid)
    action, inst_id = payload.get("action"), inst["id"]
    account = (inst.get("account") or {}).get("login") or "unknown"
    if event == "installation":
        if action == "created":
            upsert_installation(ctx, inst_id, account, now)
        elif action == "deleted":
            await detach_installation(ctx, inst_id, now)
        elif action in ("suspend", "unsuspend"):
            set_suspended(ctx, inst_id, action == "suspend")
        else:
            return JSONResponse({"status": "ignored"}, status_code=200)
    else:
        row = ctx.db.one("SELECT chat_id FROM installation WHERE installation_id = ?", inst_id)
        if row is None or row["chat_id"] is None:
            return JSONResponse({"status": "ignored"}, status_code=200)  # привязка подтянет репозитории сама
        # GitHub ждёт ответ около 10 секунд, а на синхронизацию уходит по запросу на каждый открытый PR.
        task = asyncio.create_task(_sync_repos(ctx, row["chat_id"], inst_id, delivery))
        _background.add(task)
        task.add_done_callback(_background.discard)
    with ctx.db.tx() as c:
        claim(c, delivery, now)
    return JSONResponse({"status": "accepted"}, status_code=202)
