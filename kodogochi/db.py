"""SQLite: схема v2 и чтение/запись состояния питомца.

В базу пишет один asyncio-процесс. Транзакции короткие и без сетевых вызовов внутри.
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator

from .clock import iso, parse
from .rules import PR, Flow, Pet

SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS chat (
    chat_id INTEGER PRIMARY KEY,
    owner_tg_id INTEGER NOT NULL,
    name TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 32),
    tz TEXT NOT NULL,
    public_slug TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL CHECK (status IN ('active', 'disabled')),
    demo INTEGER NOT NULL DEFAULT 0,
    llm_mode TEXT NOT NULL DEFAULT 'full' CHECK (llm_mode IN ('full', 'template')),
    created_at TEXT NOT NULL,
    delivery_blocked INTEGER NOT NULL DEFAULT 0,
    disabled_at TEXT
);

-- Установка GitHub App; chat_id пуст, пока её не привязали к чату.
CREATE TABLE IF NOT EXISTS installation (
    installation_id INTEGER PRIMARY KEY,
    chat_id INTEGER REFERENCES chat (chat_id) ON DELETE SET NULL ON UPDATE CASCADE,
    account TEXT NOT NULL,
    suspended INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS repo (
    github_repo_id INTEGER PRIMARY KEY,
    chat_id INTEGER NOT NULL REFERENCES chat (chat_id) ON DELETE CASCADE ON UPDATE CASCADE,
    installation_id INTEGER NOT NULL REFERENCES installation (installation_id) ON DELETE CASCADE,
    owner TEXT NOT NULL,
    name TEXT NOT NULL,
    private INTEGER NOT NULL DEFAULT 0,
    default_branch TEXT NOT NULL,
    connected_at TEXT NOT NULL,
    last_push_at TEXT
);
CREATE INDEX IF NOT EXISTS repo_by_chat ON repo (chat_id);

-- Одноразовые ссылки: установка App (state), привязка кодом и создание App по манифесту.
CREATE TABLE IF NOT EXISTS install_state (
    token_hash TEXT PRIMARY KEY,
    chat_id INTEGER NOT NULL REFERENCES chat (chat_id) ON DELETE CASCADE ON UPDATE CASCADE,
    tg_user_id INTEGER NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT
);

CREATE TABLE IF NOT EXISTS bind_code (
    code TEXT PRIMARY KEY,
    installation_id INTEGER NOT NULL REFERENCES installation (installation_id) ON DELETE CASCADE,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS manifest_state (
    token_hash TEXT PRIMARY KEY,
    role TEXT NOT NULL CHECK (role IN ('main', 'demo')),
    expires_at TEXT NOT NULL,
    used_at TEXT
);

CREATE TABLE IF NOT EXISTS delivery (
    delivery_id TEXT PRIMARY KEY,
    received_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pet (
    chat_id INTEGER PRIMARY KEY REFERENCES chat (chat_id) ON DELETE CASCADE ON UPDATE CASCADE,
    health INTEGER NOT NULL CHECK (health BETWEEN 0 AND 100),
    mood INTEGER NOT NULL CHECK (mood BETWEEN 0 AND 100),
    ci_state TEXT NOT NULL CHECK (ci_state IN ('unknown', 'green', 'red')),
    red_since TEXT,
    red_actor TEXT,
    sleeping INTEGER NOT NULL DEFAULT 0,
    dead INTEGER NOT NULL DEFAULT 0,
    mood_anchor_at TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ci_flow (
    repo_id INTEGER NOT NULL REFERENCES repo (github_repo_id) ON DELETE CASCADE,
    workflow_id INTEGER NOT NULL,
    workflow_name TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('unknown', 'green', 'red')),
    run_number INTEGER,
    run_attempt INTEGER,
    red_since TEXT,
    red_actor TEXT,
    PRIMARY KEY (repo_id, workflow_id)
);

CREATE TABLE IF NOT EXISTS member (
    chat_id INTEGER NOT NULL REFERENCES chat (chat_id) ON DELETE CASCADE ON UPDATE CASCADE,
    tg_user_id INTEGER NOT NULL,
    github_login_norm TEXT NOT NULL,
    alias TEXT,
    public_opt_in INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (chat_id, tg_user_id),
    UNIQUE (chat_id, github_login_norm),
    CHECK (public_opt_in = 0 OR alias IS NOT NULL)
);

CREATE TABLE IF NOT EXISTS pull_request (
    repo_id INTEGER NOT NULL REFERENCES repo (github_repo_id) ON DELETE CASCADE,
    number INTEGER NOT NULL,
    chat_id INTEGER NOT NULL REFERENCES chat (chat_id) ON DELETE CASCADE ON UPDATE CASCADE,
    author_login TEXT NOT NULL,
    opened_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('open', 'closed', 'merged')),
    draft INTEGER NOT NULL DEFAULT 0,
    first_review_at TEXT,
    eligible_since TEXT,
    last_penalty_day INTEGER NOT NULL DEFAULT 0,
    credited INTEGER NOT NULL DEFAULT 0,
    closed_at TEXT,
    PRIMARY KEY (repo_id, number)
);

CREATE TABLE IF NOT EXISTS event (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL REFERENCES chat (chat_id) ON DELETE CASCADE ON UPDATE CASCADE,
    origin TEXT NOT NULL CHECK (origin IN ('webhook', 'rule')),
    kind TEXT NOT NULL,
    source_key TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    processed_at TEXT,
    payload_min TEXT,
    UNIQUE (chat_id, origin, source_key)
);

CREATE TABLE IF NOT EXISTS journal (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL REFERENCES chat (chat_id) ON DELETE CASCADE ON UPDATE CASCADE,
    event_id INTEGER NOT NULL REFERENCES event (id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    safe_label TEXT NOT NULL,
    helper_login TEXT,
    UNIQUE (event_id, kind)
);
CREATE INDEX IF NOT EXISTS journal_by_time ON journal (chat_id, occurred_at);

CREATE TABLE IF NOT EXISTS notification (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL REFERENCES chat (chat_id) ON DELETE CASCADE ON UPDATE CASCADE,
    event_id INTEGER NOT NULL REFERENCES event (id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    dedupe_key TEXT NOT NULL,
    facts TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL CHECK (status IN
        ('pending', 'sending', 'sent', 'uncertain', 'dropped', 'expired', 'failed')),
    created_at TEXT NOT NULL,
    not_before TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    batch_id TEXT,
    telegram_message_id INTEGER,
    UNIQUE (chat_id, dedupe_key)
);

CREATE TABLE IF NOT EXISTS daily_quota (
    chat_id INTEGER NOT NULL REFERENCES chat (chat_id) ON DELETE CASCADE ON UPDATE CASCADE,
    local_date TEXT NOT NULL,
    reserved_count INTEGER NOT NULL DEFAULT 0 CHECK (reserved_count >= 0),
    PRIMARY KEY (chat_id, local_date)
);
"""


class Database:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.executescript(SCHEMA)
        self.conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)",
                          (str(SCHEMA_VERSION),))

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self.conn.execute("COMMIT")

    def one(self, sql: str, *args) -> sqlite3.Row | None:
        return self.conn.execute(sql, args).fetchone()

    def all(self, sql: str, *args) -> list[sqlite3.Row]:
        return self.conn.execute(sql, args).fetchall()

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute("INSERT INTO meta (key, value) VALUES (?, ?)"
                          " ON CONFLICT (key) DO UPDATE SET value = excluded.value", (key, value))

    def meta(self, key: str) -> str | None:
        row = self.one("SELECT value FROM meta WHERE key = ?", key)
        return row["value"] if row else None

    def close(self) -> None:
        self.conn.close()


# ---------- питомец, сборки и PR ----------

def load_pet(c: sqlite3.Connection, chat_id: int) -> Pet:
    r = c.execute("SELECT * FROM pet WHERE chat_id = ?", (chat_id,)).fetchone()
    return Pet(health=r["health"], mood=r["mood"], ci_state=r["ci_state"],
               red_since=parse(r["red_since"]), red_actor=r["red_actor"],
               sleeping=bool(r["sleeping"]), dead=bool(r["dead"]),
               mood_anchor_at=parse(r["mood_anchor_at"]))


def save_pet(c: sqlite3.Connection, chat_id: int, pet: Pet, now: datetime) -> None:
    c.execute(
        """UPDATE pet SET health=?, mood=?, ci_state=?, red_since=?, red_actor=?, sleeping=?, dead=?,
           mood_anchor_at=?, updated_at=? WHERE chat_id=?""",
        (pet.health, pet.mood, pet.ci_state, iso(pet.red_since), pet.red_actor, int(pet.sleeping),
         int(pet.dead), iso(pet.mood_anchor_at), iso(now), chat_id))


def _row_to_flow(r: sqlite3.Row) -> Flow:
    return Flow(state=r["state"], run_number=r["run_number"], run_attempt=r["run_attempt"],
                red_since=parse(r["red_since"]), red_actor=r["red_actor"])


def load_flow(c: sqlite3.Connection, repo_id: int, workflow_id: int) -> Flow:
    r = c.execute("SELECT * FROM ci_flow WHERE repo_id = ? AND workflow_id = ?", (repo_id, workflow_id)).fetchone()
    return _row_to_flow(r) if r else Flow()


def load_chat_flows(c: sqlite3.Connection, chat_id: int) -> list[Flow]:
    rows = c.execute("SELECT f.* FROM ci_flow f JOIN repo r ON r.github_repo_id = f.repo_id WHERE r.chat_id = ?",
                     (chat_id,)).fetchall()
    return [_row_to_flow(r) for r in rows]


def save_flow(c: sqlite3.Connection, repo_id: int, workflow_id: int, name: str, flow: Flow) -> None:
    c.execute(
        """INSERT INTO ci_flow (repo_id, workflow_id, workflow_name, state, run_number, run_attempt, red_since,
               red_actor) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT (repo_id, workflow_id) DO UPDATE SET workflow_name=excluded.workflow_name,
               state=excluded.state, run_number=excluded.run_number, run_attempt=excluded.run_attempt,
               red_since=excluded.red_since, red_actor=excluded.red_actor""",
        (repo_id, workflow_id, name, flow.state, flow.run_number, flow.run_attempt, iso(flow.red_since),
         flow.red_actor))


def _row_to_pr(r: sqlite3.Row) -> PR:
    return PR(repo_id=r["repo_id"], number=r["number"], author=r["author_login"], opened_at=parse(r["opened_at"]),
              state=r["state"], draft=bool(r["draft"]), eligible_since=parse(r["eligible_since"]),
              first_review_at=parse(r["first_review_at"]), last_penalty_day=r["last_penalty_day"],
              credited=bool(r["credited"]), closed_at=parse(r["closed_at"]))


def load_pr(c: sqlite3.Connection, repo_id: int, number: int) -> PR | None:
    r = c.execute("SELECT * FROM pull_request WHERE repo_id = ? AND number = ?", (repo_id, number)).fetchone()
    return _row_to_pr(r) if r else None


def load_open_prs(c: sqlite3.Connection, chat_id: int) -> list[PR]:
    rows = c.execute("SELECT * FROM pull_request WHERE chat_id = ? AND state = 'open' ORDER BY repo_id, number",
                     (chat_id,)).fetchall()
    return [_row_to_pr(r) for r in rows]


def save_pr(c: sqlite3.Connection, chat_id: int, pr: PR, now: datetime) -> None:
    c.execute(
        """INSERT INTO pull_request (repo_id, number, chat_id, author_login, opened_at, updated_at, state, draft,
               first_review_at, eligible_since, last_penalty_day, credited, closed_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT (repo_id, number) DO UPDATE SET author_login=excluded.author_login,
               updated_at=excluded.updated_at, state=excluded.state, draft=excluded.draft,
               first_review_at=excluded.first_review_at, eligible_since=excluded.eligible_since,
               last_penalty_day=excluded.last_penalty_day, credited=excluded.credited,
               closed_at=excluded.closed_at""",
        (pr.repo_id, pr.number, chat_id, pr.author, iso(pr.opened_at), iso(now), pr.state, int(pr.draft),
         iso(pr.first_review_at), iso(pr.eligible_since), pr.last_penalty_day, int(pr.credited),
         iso(pr.closed_at)))


def migrate_chat(c: sqlite3.Connection, old_id: int, new_id: int) -> None:
    """Группа стала супергруппой: ON UPDATE CASCADE переносит все дочерние записи."""
    c.execute("UPDATE chat SET chat_id = ? WHERE chat_id = ?", (new_id, old_id))
