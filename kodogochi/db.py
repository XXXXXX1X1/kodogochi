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
    disabled_at TEXT,
    digest_date TEXT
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

-- Одноразовые ссылки: установка App (state) и создание App по манифесту.
CREATE TABLE IF NOT EXISTS install_state (
    token_hash TEXT PRIMARY KEY,
    chat_id INTEGER NOT NULL REFERENCES chat (chat_id) ON DELETE CASCADE ON UPDATE CASCADE,
    tg_user_id INTEGER NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT
);

-- Мастер подключения на сайте. sid лежит в ссылке и служит ключом доступа; state_hash - последний state установки
-- App, выданный этой сессии: по нему /gh/setup возвращает человека в мастер.
CREATE TABLE IF NOT EXISTS setup_session (
    sid TEXT PRIMARY KEY,
    name TEXT CHECK (name IS NULL OR length(name) BETWEEN 1 AND 32),
    chat_id INTEGER REFERENCES chat (chat_id) ON DELETE SET NULL ON UPDATE CASCADE,
    chat_title TEXT,
    tg_user_id INTEGER,
    hint TEXT,
    state_hash TEXT,
    greet_count INTEGER NOT NULL DEFAULT 0,
    example_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS manifest_state (
    token_hash TEXT PRIMARY KEY,
    role TEXT NOT NULL CHECK (role IN ('main', 'demo')),
    expires_at TEXT NOT NULL,
    used_at TEXT
);

CREATE TABLE IF NOT EXISTS admin_session (
    token_hash TEXT PRIMARY KEY,
    expires_at TEXT NOT NULL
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

-- Успешные запуски на ветке по умолчанию: от них считаем «последнюю зелёную» для сравнения коммитов.
CREATE TABLE IF NOT EXISTS run (
    repo_id INTEGER NOT NULL REFERENCES repo (github_repo_id) ON DELETE CASCADE,
    workflow_id INTEGER NOT NULL,
    run_number INTEGER NOT NULL,
    run_attempt INTEGER NOT NULL,
    head_sha TEXT NOT NULL,
    PRIMARY KEY (repo_id, workflow_id, run_number, run_attempt)
);

-- Инцидент: workflow красный на ветке по умолчанию. rev растёт при каждом изменении, shown_rev — что уже
-- показано в Telegram; разница значит «сообщение надо переписать».
CREATE TABLE IF NOT EXISTS incident (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL REFERENCES chat (chat_id) ON DELETE CASCADE ON UPDATE CASCADE,
    repo_id INTEGER NOT NULL REFERENCES repo (github_repo_id) ON DELETE CASCADE,
    workflow_id INTEGER NOT NULL,
    workflow_name TEXT NOT NULL,
    branch TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('open', 'resolved')),
    opened_at TEXT NOT NULL,
    resolved_at TEXT,
    attempts INTEGER NOT NULL DEFAULT 1,
    run_id INTEGER NOT NULL,
    run_number INTEGER NOT NULL,
    run_attempt INTEGER NOT NULL,
    run_url TEXT,
    head_sha TEXT NOT NULL,
    job_name TEXT,
    failed_step TEXT,
    category TEXT,
    analysis TEXT,
    analysis_note TEXT,
    analyzed_key TEXT,
    analyses INTEGER NOT NULL DEFAULT 0,
    facts TEXT,
    log_tail TEXT,
    culprit_sha TEXT,
    culprit_author TEXT,
    culprit_subject TEXT,
    fix_sha TEXT,
    fix_author TEXT,
    fix_subject TEXT,
    fix_rerun INTEGER NOT NULL DEFAULT 0,
    fix_run_attempt INTEGER,
    fix_resolved INTEGER NOT NULL DEFAULT 0,
    revived INTEGER NOT NULL DEFAULT 0,
    changed_text TEXT,
    changed_sent INTEGER NOT NULL DEFAULT 0,
    fixing_by TEXT,
    flaky INTEGER NOT NULL DEFAULT 0,
    suppressed INTEGER NOT NULL DEFAULT 0,
    tg_message_id INTEGER,
    has_photo INTEGER NOT NULL DEFAULT 0,
    avatar TEXT,
    rev INTEGER NOT NULL DEFAULT 1,
    shown_rev INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS incident_open ON incident (repo_id, workflow_id) WHERE status = 'open';
CREATE INDEX IF NOT EXISTS incident_by_chat ON incident (chat_id, opened_at);
CREATE INDEX IF NOT EXISTS incident_dirty ON incident (shown_rev, rev);

CREATE TABLE IF NOT EXISTS llm_usage (
    day TEXT NOT NULL,
    kind TEXT NOT NULL,
    in_tok INTEGER NOT NULL DEFAULT 0,
    out_tok INTEGER NOT NULL DEFAULT 0,
    usd REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (day, kind)
);

-- Вопросы агенту: по ним считаются лимиты на человека и на чат.
-- Траты на Claude по чатам: один чат не должен съесть общий потолок.
CREATE TABLE IF NOT EXISTS llm_chat_usage (
    day TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    usd REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (day, chat_id)
);

CREATE TABLE IF NOT EXISTS qa_log (
    chat_id INTEGER NOT NULL REFERENCES chat (chat_id) ON DELETE CASCADE ON UPDATE CASCADE,
    tg_user_id INTEGER NOT NULL,
    asked_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS qa_by_chat ON qa_log (chat_id, asked_at);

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
    title TEXT NOT NULL DEFAULT '',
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

-- Демо-симулятор: одно состояние на демо-чат. phase = 'broken' значит, что последняя поломка ещё не откачена.
CREATE TABLE IF NOT EXISTS sim_state (
    chat_id INTEGER PRIMARY KEY REFERENCES chat (chat_id) ON DELETE CASCADE ON UPDATE CASCADE,
    repo_id INTEGER NOT NULL REFERENCES repo (github_repo_id) ON DELETE CASCADE,
    installation_id INTEGER NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    paused INTEGER NOT NULL DEFAULT 0,
    errors INTEGER NOT NULL DEFAULT 0,
    phase TEXT NOT NULL DEFAULT 'green' CHECK (phase IN ('green', 'broken')),
    scenario_id TEXT,
    scenario_cursor INTEGER NOT NULL DEFAULT 0,
    broken_at TEXT,
    forgotten INTEGER NOT NULL DEFAULT 0,
    arc TEXT,
    wrong_at TEXT,
    fix_due_at TEXT,
    last_break_at TEXT,
    last_cmd_at TEXT,
    hold_until TEXT,
    day TEXT NOT NULL DEFAULT '',
    actions INTEGER NOT NULL DEFAULT 0,
    breaks INTEGER NOT NULL DEFAULT 0,
    ticks_since_pr INTEGER NOT NULL DEFAULT 0,
    pr_number INTEGER,
    pr_branch TEXT,
    pr_path TEXT,
    pr_opened_at TEXT,
    pr_scenario_id TEXT,
    started_at TEXT NOT NULL,
    last_nudge_at TEXT
);

-- Ветки, созданные симулятором: старше суток удаляются.
CREATE TABLE IF NOT EXISTS sim_branch (
    chat_id INTEGER NOT NULL REFERENCES chat (chat_id) ON DELETE CASCADE ON UPDATE CASCADE,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (chat_id, name)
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
        self._add_column("sim_state", "forgotten", "INTEGER NOT NULL DEFAULT 0")
        for column in ("arc", "wrong_at", "fix_due_at", "pr_scenario_id"):
            self._add_column("sim_state", column, "TEXT")
        self.conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)",
                          (str(SCHEMA_VERSION),))

    def _add_column(self, table: str, column: str, ddl: str) -> None:
        """CREATE IF NOT EXISTS не дополняет таблицы боевой базы, созданные до появления колонки."""
        if column not in {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}:
            self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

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

    def member(self, chat_id: int, login: str) -> sqlite3.Row | None:
        return self.one("SELECT tg_user_id, alias FROM member WHERE chat_id = ? AND github_login_norm = ?",
                        chat_id, login.lower())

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


def _row_to_flow(r: sqlite3.Row, flaky: bool = False) -> Flow:
    return Flow(state=r["state"], run_number=r["run_number"], run_attempt=r["run_attempt"],
                red_since=parse(r["red_since"]), red_actor=r["red_actor"], flaky=flaky)


def load_flow(c: sqlite3.Connection, repo_id: int, workflow_id: int) -> Flow:
    r = c.execute("SELECT * FROM ci_flow WHERE repo_id = ? AND workflow_id = ?", (repo_id, workflow_id)).fetchone()
    return _row_to_flow(r) if r else Flow()


def load_chat_flows(c: sqlite3.Connection, chat_id: int) -> list[Flow]:
    """Флаки: красный workflow с открытым инцидентом, помеченным «флак», здоровье не уменьшает."""
    rows = c.execute(
        "SELECT f.*, EXISTS (SELECT 1 FROM incident i WHERE i.repo_id = f.repo_id AND i.workflow_id = f.workflow_id"
        " AND i.status = 'open' AND i.flaky = 1) AS flaky FROM ci_flow f"
        " JOIN repo r ON r.github_repo_id = f.repo_id WHERE r.chat_id = ?", (chat_id,)).fetchall()
    return [_row_to_flow(r, bool(r["flaky"])) for r in rows]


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
    return PR(repo_id=r["repo_id"], number=r["number"], author=r["author_login"], title=r["title"],
              opened_at=parse(r["opened_at"]),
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
        """INSERT INTO pull_request (repo_id, number, chat_id, author_login, title, opened_at, updated_at, state,
               draft, first_review_at, eligible_since, last_penalty_day, credited, closed_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT (repo_id, number) DO UPDATE SET author_login=excluded.author_login, title=excluded.title,
               updated_at=excluded.updated_at, state=excluded.state, draft=excluded.draft,
               first_review_at=excluded.first_review_at, eligible_since=excluded.eligible_since,
               last_penalty_day=excluded.last_penalty_day, credited=excluded.credited,
               closed_at=excluded.closed_at""",
        (pr.repo_id, pr.number, chat_id, pr.author, pr.title, iso(pr.opened_at), iso(now), pr.state, int(pr.draft),
         iso(pr.first_review_at), iso(pr.eligible_since), pr.last_penalty_day, int(pr.credited),
         iso(pr.closed_at)))


def migrate_chat(c: sqlite3.Connection, old_id: int, new_id: int) -> None:
    """Группа стала супергруппой: ON UPDATE CASCADE переносит все дочерние записи."""
    c.execute("UPDATE chat SET chat_id = ? WHERE chat_id = ?", (new_id, old_id))
