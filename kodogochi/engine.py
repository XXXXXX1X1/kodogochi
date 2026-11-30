"""Движок: применяет правила к базе.

Вызывается из обработчика webhook, подключения репозиториев и таймеров. Всё внутри одной
транзакции, которую открывает вызывающий код; сетевых вызовов здесь нет.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import incident_db
from . import rules as R
from .clock import iso, parse
from .render import duration
from .sim_scenarios import PERSONAS, persona_of, reviewer_for
from .db import (load_chat_flows, load_flow, load_open_prs, load_pet, load_pr, save_flow, save_pet,
                 save_pr)

NORMAL_TTL = timedelta(hours=24)
PRIORITY_TTL = timedelta(hours=48)


def label(kind: str, facts: dict, private: bool) -> str:
    pr = "PR" if private or "pr_number" not in facts else f"PR #{facts['pr_number']}"
    return {
        "ci_failed": "Сборка не прошла",
        "ci_fixed": "Сборка снова зелёная",
        "died": f"Питомец умер: красная сборка {duration(facts.get('red_minutes', 5 * 1440))}",
        "revived": "Питомец воскрес: сборку починили",
        "pr_overdue": f"{pr} долго ждёт ревью",
        "pr_opened": f"{pr} открыт, ждёт ревью",
        "pr_reviewed": f"{pr} получил ревью",
        "pr_merged": f"{pr} принят",
        "friday_push": "Правка в основную ветку в пятницу вечером",
        "fell_asleep": "Питомец уснул: неделя без правок",
        "woke": "Питомец проснулся",
    }[kind]


def _norm_login(login: str | None) -> str | None:
    if login in PERSONAS:  # имя персонажа демо-команды, не логин GitHub: регистр сохраняем
        return login
    return login.lower() if login else None


def _context_facts(c: sqlite3.Connection, chat_id: int, e: R.Effect) -> dict:
    """Подробности для текста в чате: репозиторий, PR (название, автор, ссылка), список репозиториев при спячке."""
    out: dict = {}
    repo = c.execute("SELECT owner, name FROM repo WHERE github_repo_id = ?", (e.facts.get("repo_id"),)).fetchone()
    if repo:
        out["repo"] = f"{repo['owner']}/{repo['name']}"
    if repo and "pr_number" in e.facts:
        pr = load_pr(c, e.facts["repo_id"], e.facts["pr_number"])
        out["pr_url"] = f"https://github.com/{out['repo']}/pull/{e.facts['pr_number']}"
        if pr:
            out["pr_title"], out["pr_author"] = pr.title, pr.author
    if e.kind == "fell_asleep":
        rows = c.execute("SELECT owner, name FROM repo WHERE chat_id = ? ORDER BY owner, name", (chat_id,))
        out["repos"] = [f"{r['owner']}/{r['name']}" for r in rows]
    return out


def record(c: sqlite3.Connection, chat_id: int, effects: list[R.Effect], now: datetime,
           event_id: int | None = None, origin: str = "rule", notify: bool = True) -> int:
    """Журнал и очередь для переходов. Возвращает число новых записей журнала."""
    pet = load_pet(c, chat_id)
    written = 0
    for e in effects:
        eid = event_id
        if eid is None:
            cur = c.execute(
                "INSERT OR IGNORE INTO event (chat_id, origin, kind, source_key, occurred_at, processed_at)"
                " VALUES (?, ?, ?, ?, ?, ?)", (chat_id, origin, e.kind, e.key, iso(now), iso(now)))
            if cur.rowcount == 0:
                continue  # этот переход уже записан
            eid = cur.lastrowid
        repo = c.execute("SELECT private FROM repo WHERE github_repo_id = ?", (e.facts.get("repo_id"),)).fetchone()
        cur = c.execute(
            "INSERT OR IGNORE INTO journal (chat_id, event_id, kind, occurred_at, safe_label, helper_login)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (chat_id, eid, e.kind, iso(now), label(e.kind, e.facts, bool(repo and repo["private"])),
             _norm_login(e.helper)))
        written += cur.rowcount
        if notify and e.notify:
            facts = {**e.facts, **_context_facts(c, chat_id, e), "health": pet.health, "mood": pet.mood,
                     "person": _norm_login(e.person)}
            if pet.red_since:
                facts.setdefault("red_minutes", int((now - pet.red_since).total_seconds() // 60))
            ttl = PRIORITY_TTL if e.priority else NORMAL_TTL
            c.execute(
                "INSERT OR IGNORE INTO notification (chat_id, event_id, kind, dedupe_key, facts, priority,"
                " status, created_at, not_before, expires_at) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)",
                (chat_id, eid, e.kind, e.key, json.dumps(facts, ensure_ascii=False), e.priority,
                 iso(now), iso(now), iso(now + ttl)))
    return written


# ---------- события GitHub ----------

def refresh_ci(c: sqlite3.Connection, chat_id: int, pet: R.Pet, key: str, actor: str | None) -> list[R.Effect]:
    return R.sync_ci(pet, load_chat_flows(c, chat_id), key, actor)


def process_event(c: sqlite3.Connection, chat: sqlite3.Row, repo: sqlite3.Row, event_id: int, ev: dict,
                  now: datetime, rules: R.Rules) -> None:
    chat_id, repo_id = chat["chat_id"], repo["github_repo_id"]
    pet = load_pet(c, chat_id)
    effects: list[R.Effect] = []
    kind = ev["type"]

    if kind == "push":
        if not ev["deleted"]:
            c.execute("UPDATE repo SET last_push_at = ? WHERE github_repo_id = ?"
                      " AND (last_push_at IS NULL OR last_push_at < ?)", (iso(ev["at"]), repo_id, iso(ev["at"])))
        local = ev["at"].astimezone(ZoneInfo(chat["tz"]))
        effects = R.apply_push(pet, ev["branch"], repo["default_branch"], ev["deleted"], ev["after"],
                               ev["pusher"], local, rules)

    elif kind == "ci":
        if ev["branch"] == repo["default_branch"]:
            flow = load_flow(c, repo_id, ev["workflow_id"])
            if R.apply_run(flow, ev["conclusion"], ev["run_number"], ev["run_attempt"], ev["actor"], now):
                save_flow(c, repo_id, ev["workflow_id"], ev["workflow_name"], flow)
                key = f"{repo_id}:{ev['workflow_id']}:{ev['run_number']}:{ev['run_attempt']}"
                effects = refresh_ci(c, chat_id, pet, key, ev["actor"])
                effects += R.tick_health(pet, now, rules)
                incident_db.on_run(c, chat, repo, ev, red=ev["conclusion"] in R.RED_CONCLUSIONS,
                                   revived=any(e.kind == "revived" for e in effects), now=now)

    elif kind == "pr":
        # PR симулятора открывает и сливает бот приложения: в демо называем персонажей, а не бота
        persona = persona_of(ev["body"]) if chat["demo"] else None
        merger = reviewer_for(persona) if persona and (ev["merger"] or "").endswith("[bot]") else ev["merger"]
        pr = load_pr(c, repo_id, ev["number"]) or R.PR(repo_id, ev["number"], persona or ev["author"],
                                                       ev["created_at"])
        pr.author = persona or pr.author
        pr.title = ev["title"] or pr.title
        if ev["action"] == "closed":
            effects = R.apply_pr_closed(pet, pr, ev["merged"], merger, now, rules)
        else:
            R.pr_open_event(pr, ev["action"], ev["draft"], now)
            if persona and ev["action"] == "opened" and not ev["draft"]:  # PR настоящих команд молчат
                effects = [R.Effect("pr_opened", f"pr_opened:{repo_id}:{ev['number']}",
                                    facts={"pr_number": ev["number"], "persona": persona})]
        save_pr(c, chat_id, pr, now)

    elif kind == "review":
        pr = load_pr(c, repo_id, ev["number"]) or R.PR(repo_id, ev["number"], ev["author"], ev["created_at"],
                                                       draft=ev["draft"], title=ev["title"])
        if pr.state == "open" and pr.eligible_since is None and not pr.draft and not pr.credited:
            pr.eligible_since = pr.opened_at
        if pr.state == "open":  # ревью закрытого без слияния PR бонуса не даёт
            effects = R.apply_review(pet, pr, ev["reviewer"], now, rules)
        save_pr(c, chat_id, pr, now)

    for e in effects:
        e.facts.setdefault("repo_id", repo_id)
    save_pet(c, chat_id, pet, now)
    record(c, chat_id, effects, now, event_id=event_id)


# ---------- подключение и отключение репозиториев ----------

def add_repo(c: sqlite3.Connection, chat_id: int, installation_id: int, info: dict, prs: list[dict],
             now: datetime) -> None:
    """Репозиторий из установки: запись и тихий первичный снимок открытых PR (без уведомлений)."""
    repo_id = info["id"]
    # Код приватных репозиториев не уходит в Claude, пока администратор не включит /deep on.
    if info.get("private") and not c.execute("SELECT 1 FROM repo WHERE chat_id = ? AND private = 1",
                                             (chat_id,)).fetchone():
        c.execute("UPDATE chat SET llm_mode = 'template' WHERE chat_id = ?", (chat_id,))
    c.execute(
        "INSERT INTO repo (github_repo_id, chat_id, installation_id, owner, name, private, default_branch,"
        " connected_at, last_push_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT (github_repo_id) DO UPDATE SET installation_id = excluded.installation_id,"
        " owner = excluded.owner, name = excluded.name, private = excluded.private,"
        " default_branch = excluded.default_branch",
        (repo_id, chat_id, installation_id, info["owner"]["login"], info["name"], int(bool(info.get("private"))),
         info["default_branch"], iso(now), info.get("pushed_at")))
    for p in prs:
        pr = load_pr(c, repo_id, p["number"])
        if pr is not None:
            continue
        pr = R.PR(repo_id, p["number"], p["author"].lower(), p["created_at"], credited=p["reviewed"],
                  title=p["title"])
        R.pr_open_event(pr, "opened", p["draft"], now)
        save_pr(c, chat_id, pr, now)


def set_private(c: sqlite3.Connection, chat_id: int, repo_id: int, private: bool) -> None:
    """Видимость репозитория изменилась на GitHub. Ставший приватным закрывается от Claude и публичной страницы."""
    c.execute("UPDATE repo SET private = ? WHERE github_repo_id = ? AND chat_id = ?", (int(private), repo_id, chat_id))
    if private:
        c.execute("UPDATE chat SET llm_mode = 'template' WHERE chat_id = ?", (chat_id,))


def remove_repos(c: sqlite3.Connection, chat_id: int, repo_ids: list[int], now: datetime) -> None:
    for repo_id in repo_ids:
        c.execute("DELETE FROM repo WHERE github_repo_id = ? AND chat_id = ?", (repo_id, chat_id))
    resync_pet(c, chat_id, f"removed:{iso(now)}", now)


def resync_pet(c: sqlite3.Connection, chat_id: int, key: str, now: datetime) -> None:
    """Пересчитать болезнь по текущим workflow (репозиторий убрали, инцидент отметили флаком)."""
    pet = load_pet(c, chat_id)
    effects = refresh_ci(c, chat_id, pet, key, None)
    save_pet(c, chat_id, pet, now)
    record(c, chat_id, effects, now, notify=False)


def tick_team(c: sqlite3.Connection, chat_id: int, now: datetime, rules: R.Rules, notify: bool = True) -> None:
    """Ступени красной сборки: здоровье, штрафы за PR, восстановление настроения, спячка."""
    repos = c.execute("SELECT last_push_at, connected_at FROM repo WHERE chat_id = ?", (chat_id,)).fetchall()
    if not repos:
        return
    pet = load_pet(c, chat_id)
    prs = load_open_prs(c, chat_id)
    # Спячка считается не раньше подключения: старые правки — история, а не повод уснуть сразу.
    marks = [t for r in repos for t in (parse(r["last_push_at"]), parse(r["connected_at"])) if t is not None]
    health = pet.health
    effects = R.tick(pet, prs, max(marks), now, rules)
    if pet.health != health:  # новая ступень здоровья: подпись и аватар открытого инцидента перерисует IncidentService
        c.execute("UPDATE incident SET rev = rev + 1 WHERE chat_id = ? AND status = 'open'", (chat_id,))
    for pr in prs:
        save_pr(c, chat_id, pr, now)
    save_pet(c, chat_id, pet, now)
    record(c, chat_id, effects, now, notify=notify)
