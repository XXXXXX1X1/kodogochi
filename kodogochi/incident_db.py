"""Состояние инцидентов в базе. Вызывается из транзакции вебхука; сети и Telegram здесь нет.

Инцидент открыт, пока workflow красный на ветке по умолчанию. Каждое изменение увеличивает rev:
фоновая задача сравнивает rev с shown_rev и понимает, что сообщение в Telegram надо переписать.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, time
from zoneinfo import ZoneInfo

from .clock import iso
from .context import redact

DAILY_CAP = 20  # сообщений об инцидентах в сутки на чат
DEMO_DAILY_CAP = 40  # демо-чат: поломок до 40 в сутки
RUNS_KEPT = 20


def count_today(c: sqlite3.Connection, chat_id: int, tz: str, now: datetime) -> int:
    local = now.astimezone(ZoneInfo(tz))
    midnight = datetime.combine(local.date(), time.min, tzinfo=local.tzinfo)
    return c.execute("SELECT COUNT(*) FROM incident WHERE chat_id = ? AND suppressed = 0 AND opened_at >= ?",
                     (chat_id, iso(midnight))).fetchone()[0]


def open_one(c: sqlite3.Connection, repo_id: int, workflow_id: int) -> sqlite3.Row | None:
    return c.execute("SELECT * FROM incident WHERE repo_id = ? AND workflow_id = ? AND status = 'open'",
                     (repo_id, workflow_id)).fetchone()


def last_green(c: sqlite3.Connection, repo_id: int, workflow_id: int, run_number: int, run_attempt: int) -> str | None:
    row = c.execute(
        "SELECT head_sha FROM run WHERE repo_id = ? AND workflow_id = ? AND (run_number, run_attempt) < (?, ?)"
        " ORDER BY run_number DESC, run_attempt DESC LIMIT 1", (repo_id, workflow_id, run_number, run_attempt)
    ).fetchone()
    return row["head_sha"] if row else None


def _record_green(c: sqlite3.Connection, repo_id: int, ev: dict) -> None:
    c.execute("INSERT OR IGNORE INTO run (repo_id, workflow_id, run_number, run_attempt, head_sha)"
              " VALUES (?, ?, ?, ?, ?)", (repo_id, ev["workflow_id"], ev["run_number"], ev["run_attempt"],
                                          ev["head_sha"]))
    c.execute("DELETE FROM run WHERE repo_id = ? AND workflow_id = ? AND (run_number, run_attempt) NOT IN"
              " (SELECT run_number, run_attempt FROM run WHERE repo_id = ? AND workflow_id = ?"
              " ORDER BY run_number DESC, run_attempt DESC LIMIT ?)",
              (repo_id, ev["workflow_id"], repo_id, ev["workflow_id"], RUNS_KEPT))


def on_run(c: sqlite3.Connection, chat: sqlite3.Row, repo: sqlite3.Row, ev: dict, red: bool, revived: bool,
           now: datetime) -> int | None:
    """Принятый запуск workflow на ветке по умолчанию. Возвращает id инцидента, который изменился."""
    repo_id = repo["github_repo_id"]
    row = open_one(c, repo_id, ev["workflow_id"])
    if not red:
        _record_green(c, repo_id, ev)
        if row is None:
            return None
        c.execute(
            "UPDATE incident SET status = 'resolved', resolved_at = ?, fix_sha = ?, fix_author = ?, fix_subject = ?,"
            " fix_rerun = ?, fix_run_attempt = ?, revived = ?, rev = rev + 1 WHERE id = ?",
            (iso(now), ev["head_sha"], ev["commit_author"], redact(ev["commit_subject"]),
             int(ev["head_sha"] == row["head_sha"]), ev["run_attempt"], int(revived), row["id"]))
        return row["id"]
    run = (ev["run_id"], ev["run_number"], ev["run_attempt"], ev["run_url"], ev["head_sha"])
    if row is None:
        cap = DEMO_DAILY_CAP if chat["demo"] else DAILY_CAP
        suppressed = count_today(c, chat["chat_id"], chat["tz"], now) >= cap
        cur = c.execute(
            "INSERT INTO incident (chat_id, repo_id, workflow_id, workflow_name, branch, status, opened_at,"
            " run_id, run_number, run_attempt, run_url, head_sha, suppressed)"
            " VALUES (?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, ?, ?, ?)",
            (chat["chat_id"], repo_id, ev["workflow_id"], ev["workflow_name"], ev["branch"], iso(now), *run,
             int(suppressed)))
        return cur.lastrowid
    c.execute("UPDATE incident SET attempts = attempts + 1, run_id = ?, run_number = ?, run_attempt = ?,"
              " run_url = ?, head_sha = ?, rev = rev + 1 WHERE id = ?", (*run, row["id"]))
    return row["id"]


def dirty_ids(c: sqlite3.Connection) -> list[int]:
    """Изменения, которые ещё надо показать. Чаты, куда бот не может писать, ждут: после разблокировки догоним."""
    rows = c.execute(
        "SELECT i.id FROM incident i JOIN chat c ON c.chat_id = i.chat_id WHERE i.rev > i.shown_rev"
        " AND i.suppressed = 0 AND c.status = 'active' AND c.delivery_blocked = 0 ORDER BY i.id").fetchall()
    return [r["id"] for r in rows]
