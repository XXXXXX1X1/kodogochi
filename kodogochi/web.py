"""Страница питомца, бейдж и проверка запуска. Открытые маршруты только читают."""
from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.templating import Jinja2Templates

from .art import avatar_for_view
from .art import badge_svg as render_badge
from .clock import iso, parse
from .db import load_pet
from .ghapp import ROLES
from .render import duration
from .rules import view as pet_view

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

PAGE_SIZE = 25
WINDOW = timedelta(days=14)
MONTHS = ["янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"]
VIEW_TITLE = {"ok": "бодр", "sad": "грустит", "sick": "болеет", "sleeping": "спит", "dead": "умер"}
KIND_ICON = {"ci_failed": "🤒", "ci_fixed": "💊", "died": "🪦", "revived": "✨", "pr_overdue": "😔",
             "pr_opened": "📝", "pr_reviewed": "👀", "pr_merged": "🎉", "friday_push": "😱", "fell_asleep": "😴",
             "woke": "☀️", "connected": "🔌"}
GALLERY = [
    ("happy", "Всё зелёное", "Сборка проходит, PR проверяют"),
    ("thinking", "Разбираю лог", "Сборка упала, смотрит, что сломалось"),
    ("sick", "Болеет", "Красная сборка на основной ветке"),
    ("very_sick", "Совсем плох", "Долго красная или падает снова и снова"),
    ("worried", "Не уверен", "Разбор с догадкой или похоже на флак"),
    ("sad", "Грустит", "PR давно ждёт ревью"),
    ("proud", "Гордится", "Починили сборку, проверили или приняли PR"),
    ("panic", "Паникует", "Правка в основную ветку в пятницу вечером"),
    ("sleeping", "Спит", "Неделю никто ничего не менял"),
    ("dead", "Умер", "Красная сборка так и не нашла починку"),
    ("revived", "Воскрес", "Зелёная сборка вернула питомца к жизни"),
]
MAX_CARDS = 30
MAX_WAITING_PRS = 5


def fmt_time(value: str, tz: str) -> str:
    dt = parse(value).astimezone(ZoneInfo(tz))
    return f"{dt.day} {MONTHS[dt.month - 1]}, {dt:%H:%M}"


def page_error(request: Request, status: int, message: str) -> HTMLResponse:
    return templates.TemplateResponse(request, "error.html", {"message": message}, status_code=status)


def active_team(ctx, slug: str):
    return ctx.db.one("SELECT * FROM chat WHERE public_slug = ? AND status = 'active'", slug)


def author_name(name: str | None, members: dict) -> str | None:
    """Имя из коммита; участник чата, не согласившийся на показ, скрыт, согласившийся виден под своим именем."""
    if not name:
        return None
    member = members.get(name.lower())
    if member is None:
        return name
    return member["alias"] if member["public_opt_in"] else "участник команды"


def incident_card(row, tz: str, now, members: dict) -> dict:
    """Карточка инцидента. У приватного репозитория ни кода, ни путей, ни логинов, ни названий."""
    opened = parse(row["opened_at"])
    end = parse(row["resolved_at"]) if row["resolved_at"] else now
    card = {"open": row["status"] == "open", "private": bool(row["private"]),
            "opened": fmt_time(row["opened_at"], tz), "downtime": duration(int((end - opened).total_seconds() // 60)),
            "attempts": row["attempts"], "flaky": bool(row["flaky"]), "rerun": bool(row["fix_rerun"]),
            "revived": bool(row["revived"])}
    if row["private"]:
        return card
    base = f"https://github.com/{row['owner']}/{row['name']}"
    analysis = json.loads(row["analysis"]) if row["analysis"] else {}
    culprit = None
    if row["culprit_sha"]:
        culprit = {"sha": row["culprit_sha"][:7], "url": f"{base}/commit/{row['culprit_sha']}",
                   "subject": row["culprit_subject"], "author": author_name(row["culprit_author"], members)}
    fixed = None
    if row["status"] == "resolved" and row["fix_sha"]:
        fixed = {"sha": row["fix_sha"][:7], "url": f"{base}/commit/{row['fix_sha']}",
                 "author": author_name(row["fix_author"], members)}
    card.update(repo=f"{row['owner']}/{row['name']}", repo_url=base, workflow=row["workflow_name"],
                headline=analysis.get("headline") or "Сборка упала", step=row["failed_step"],
                location=analysis.get("where"), why=analysis.get("why"), culprit=culprit, fixed=fixed)
    return card


@router.get("/healthz")
async def healthz(request: Request):
    ctx = request.app.state.ctx
    return JSONResponse({"status": "ok", "last_webhook_at": ctx.db.meta("last_webhook_at"),
                         "last_sim_tick_at": ctx.db.meta("last_sim_tick_at"),
                         "llm_ok": ctx.analyst.blocked(True) is None, "llm_backend": ctx.analyst.backend,
                         "apps": {role: role in ctx.apps for role in ROLES}})


def live_demo(ctx) -> dict | None:
    """Питомец демо-группы для карточки на главной: состояние, открытый инцидент или последняя починка."""
    team = ctx.db.one("SELECT * FROM chat WHERE demo = 1 AND status = 'active' ORDER BY chat_id LIMIT 1")
    if team is None:
        return None
    now, pet = ctx.clock.now(), load_pet(ctx.db.conn, team["chat_id"])
    view = pet_view(pet)
    members = {m["github_login_norm"]: m for m in ctx.db.all(
        "SELECT github_login_norm, alias, public_opt_in FROM member WHERE chat_id = ?", team["chat_id"])}
    columns = "SELECT i.*, r.owner, r.name, r.private FROM incident i JOIN repo r ON r.github_repo_id = i.repo_id"
    open_row = ctx.db.one(f"{columns} WHERE i.chat_id = ? AND i.status = 'open' AND i.flaky = 0"
                          " ORDER BY i.opened_at LIMIT 1", team["chat_id"])
    status = "всё зелёное" if view == "ok" else VIEW_TITLE[view]
    if open_row is not None:
        card = incident_card(open_row, team["tz"], now, members)
        what = "в приватном репозитории упала сборка" if card["private"] else card["headline"]
        where = f" в {card['location']}" if card.get("location") and card["location"] not in what else ""
        status = f"{'умер' if pet.dead else 'болеет'}: {what}{where}, {card['downtime']}"
    elif (done := ctx.db.one(f"{columns} WHERE i.chat_id = ? AND i.status = 'resolved' ORDER BY i.resolved_at DESC"
                             " LIMIT 1", team["chat_id"])) is not None:
        card = incident_card(done, team["tz"], now, members)
        ago = duration(int((now - parse(done["resolved_at"])).total_seconds() // 60))
        who = (card.get("fixed") or {}).get("author")
        status += f", {'починил ' + who if who else 'починили'} {ago} назад"
    return {"name": team["name"], "slug": team["public_slug"], "view": view, "title": VIEW_TITLE[view], "pet": pet,
            "avatar": avatar_for_view(view, pet.health), "status": status}


@router.get("/", response_class=HTMLResponse)
async def landing(request: Request):
    ctx = request.app.state.ctx
    return templates.TemplateResponse(request, "landing.html", {
        "bot_username": ctx.bot_username, "gallery": GALLERY, "demo_url": ctx.settings.demo_group_url,
        "live": live_demo(ctx)})


@router.get("/p/{slug}", response_class=HTMLResponse)
async def pet_page(request: Request, slug: str, page: str = "1"):
    ctx = request.app.state.ctx
    if not page.isdigit() or int(page) < 1 or int(page) > 10_000:
        return page_error(request, 400, "Неверный номер страницы журнала.")
    team = active_team(ctx, slug)
    if team is None:
        return page_error(request, 404, "Страница питомца недоступна.")
    chat_id, number, tz, now = team["chat_id"], int(page), team["tz"], ctx.clock.now()
    pet = load_pet(ctx.db.conn, chat_id)
    repos = ctx.db.all("SELECT owner, name, private FROM repo WHERE chat_id = ? ORDER BY owner, name", chat_id)
    since = iso(now - WINDOW)
    rows = ctx.db.all("SELECT kind, occurred_at, safe_label FROM journal WHERE chat_id = ? AND occurred_at >= ?"
                      " ORDER BY occurred_at DESC, id DESC LIMIT ? OFFSET ?",
                      chat_id, since, PAGE_SIZE + 1, (number - 1) * PAGE_SIZE)
    members = {m["github_login_norm"]: m for m in ctx.db.all(
        "SELECT github_login_norm, alias, public_opt_in FROM member WHERE chat_id = ?", chat_id)}
    incidents = ctx.db.all(
        "SELECT i.*, r.owner, r.name, r.private FROM incident i JOIN repo r ON r.github_repo_id = i.repo_id"
        " WHERE i.chat_id = ? AND (i.status = 'open' OR i.resolved_at >= ?) ORDER BY (i.status = 'open') DESC, i.opened_at DESC LIMIT ?",
        chat_id, since, MAX_CARDS)
    cards = [incident_card(r, tz, now, members) for r in incidents]
    fixers = ctx.db.all(
        "SELECT i.fix_author, COUNT(*) AS times FROM incident i JOIN repo r ON r.github_repo_id = i.repo_id"
        " WHERE i.chat_id = ? AND i.status = 'resolved' AND i.fix_rerun = 0 AND i.fix_author IS NOT NULL"
        " AND i.resolved_at >= ? AND r.private = 0 GROUP BY i.fix_author ORDER BY times DESC, i.fix_author LIMIT 5",
        chat_id, since)
    waiting = ctx.db.all(
        "SELECT p.number, p.title, p.opened_at, r.owner, r.name, r.private FROM pull_request p JOIN repo r"
        " ON r.github_repo_id = p.repo_id WHERE p.chat_id = ? AND p.state = 'open' AND p.draft = 0"
        " AND p.first_review_at IS NULL ORDER BY p.opened_at", chat_id)
    public_waiting = [p for p in waiting if not p["private"]][:MAX_WAITING_PRS]
    view = pet_view(pet)
    url = f"{ctx.settings.public_url}/p/{slug}"
    return templates.TemplateResponse(request, "pet.html", {
        "name": team["name"], "slug": slug, "view": view, "title": VIEW_TITLE[view], "pet": pet,
        "avatar": avatar_for_view(view, pet.health),
        "open_cards": [c for c in cards if c["open"]], "past_cards": [c for c in cards if not c["open"]],
        "fixers": [{"name": author_name(f["fix_author"], members), "times": f["times"]} for f in fixers],
        "waiting": [{"title": p["title"] or f"PR #{p['number']}", "number": p["number"],
                     "url": f"https://github.com/{p['owner']}/{p['name']}/pull/{p['number']}",
                     "repo": f"{p['owner']}/{p['name']}", "age": duration(int((now - parse(p["opened_at"])).total_seconds() // 60))}
                    for p in public_waiting],
        "hidden_waiting": sum(1 for p in waiting if p["private"]),
        "events": [{"time": fmt_time(r["occurred_at"], tz), "label": r["safe_label"],
                    "icon": KIND_ICON.get(r["kind"], "•")} for r in rows[:PAGE_SIZE]],
        "page": number, "has_next": len(rows) > PAGE_SIZE,
        "repos": [f"{r['owner']}/{r['name']}" for r in repos if not r["private"]],
        "hidden_repos": sum(1 for r in repos if r["private"]),
        "badge_md": f"[![Кодогочи {team['name']}]({url}/badge.svg)]({url})",
        "bot_username": ctx.bot_username})


@router.get("/p/{slug}/badge.svg")
async def badge(request: Request, slug: str):
    ctx = request.app.state.ctx
    team = active_team(ctx, slug)
    if team is None:
        return Response("Страница питомца недоступна", status_code=404, media_type="text/plain; charset=utf-8")
    pet = load_pet(ctx.db.conn, team["chat_id"])
    svg = render_badge(team["name"], pet_view(pet), pet.health)
    return Response(svg, media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=60"})
