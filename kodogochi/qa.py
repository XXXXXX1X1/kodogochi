"""Вопросы агенту: ответ на сообщение бота или /ask. Claude сам просит нужные данные через инструменты.

Инструменты только читают, а чат подставляет сервер: модель не может заглянуть в чужой чат. Всё, что вернули
инструменты, идёт в модель как данные в теге untrusted_data. Цикл ручной и короткий: не больше четырёх запросов.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import re
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import httpx

from .analyst import UNAVAILABLE, Rejected, neutralize, prose
from .clock import iso, parse
from .context import commit_from, fit_patches
from .db import load_open_prs, load_pet
from .github import GitHubError
from .rules import view

log = logging.getLogger("kodogochi.qa")

MAX_TURNS = 4
MAX_TOKENS = 2000
TOTAL_TIMEOUT = 120.0
PER_USER, USER_WINDOW = 5, timedelta(minutes=10)
PER_CHAT_DAY = 25
QUESTION_LIMIT = 500
ANSWER_LIMIT = 900
RESULT_LIMIT = 6000
LOG_LINE_LIMIT = 300
SHA = re.compile(r"^[0-9a-f]{7,40}$")
SHA_IN_TEXT = re.compile(r"\b(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b")
CLI_LOG_LIMIT = 4000
NO_TOOLS = ("\n\nИнструментов у тебя нет: нужные данные уже приложены к вопросу в тегах untrusted_data. "
            "Нет нужного в них: так и скажи.")

MESSAGES = {
    "private": "Для этого чата ИИ выключен: код приватных репозиториев не уходит в Claude. "
               "Администратор может включить его командой /deep on.",
    "unavailable": "Отвечать я сейчас не могу: Claude недоступен. Попробуйте позже.",
    "budget": "На сегодня лимит ИИ исчерпан, отвечу завтра. Разборы падений идут по шаблону.",
    "user": f"Вы уже задали {PER_USER} вопросов за 10 минут. Дайте мне передохнуть и спросите чуть позже.",
    "chat": f"Сегодня в этом чате уже {PER_CHAT_DAY} вопросов, это мой лимит на сутки. Продолжим завтра.",
    "long": f"Вопрос длинноват: уложитесь в {QUESTION_LIMIT} символов.",
    "rejected": "Не получилось собрать внятный ответ. Переформулируйте вопрос, пожалуйста.",
    "stuck": "Не успел разобраться за отведённые шаги. Спросите поуже, например про один инцидент.",
}

TOOLS = [
    {"name": "get_incidents",
     "description": "Последние инциденты чата (упавшие сборки), новые первыми: id, репозиторий, workflow, статус, "
                    "заголовок разбора, где упало, подозреваемый коммит, кто починил, простой.",
     "input_schema": {"type": "object", "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 10}},
                      "additionalProperties": False}},
    {"name": "get_failed_log",
     "description": "Хвост лога упавшего шага инцидента. grep оставляет только строки с этой подстрокой "
                    "(без учёта регистра), tail_lines до 80 последних строк.",
     "input_schema": {"type": "object", "properties": {
         "incident_id": {"type": "integer"}, "grep": {"type": "string", "maxLength": 80},
         "tail_lines": {"type": "integer", "minimum": 1, "maximum": 80}},
         "required": ["incident_id"], "additionalProperties": False}},
    {"name": "get_commit_diff",
     "description": "Автор, сообщение и дифф коммита из репозиториев чата по sha (от 7 символов).",
     "input_schema": {"type": "object", "properties": {"sha": {"type": "string", "maxLength": 40}},
                      "required": ["sha"], "additionalProperties": False}},
    {"name": "list_open_prs",
     "description": "Открытые PR репозиториев чата: номер, название, автор, сколько ждёт ревью.",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "get_pet",
     "description": "Состояние питомца: здоровье, настроение, болеет ли, спит ли, сколько красных сборок.",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
]
# Кэш подсказок: инструменты и системный промпт одинаковы во всех вопросах.
CACHED_TOOLS = [*TOOLS[:-1], {**TOOLS[-1], "cache_control": {"type": "ephemeral"}}]


def limit_message(db, clock, chat, user_id: int) -> str | None:
    now = clock.now()
    mine = db.one("SELECT COUNT(*) AS n FROM qa_log WHERE chat_id = ? AND tg_user_id = ? AND asked_at >= ?",
                  chat["chat_id"], user_id, iso(now - USER_WINDOW))["n"]
    if mine >= PER_USER:
        return MESSAGES["user"]
    local = now.astimezone(ZoneInfo(chat["tz"]))
    midnight = datetime.combine(local.date(), time.min, tzinfo=local.tzinfo)
    today = db.one("SELECT COUNT(*) AS n FROM qa_log WHERE chat_id = ? AND asked_at >= ?",
                   chat["chat_id"], iso(midnight))["n"]
    return MESSAGES["chat"] if today >= PER_CHAT_DAY else None


def _minutes(start: str, end: str) -> int:
    return int((parse(end) - parse(start)).total_seconds() // 60)


class Tools:
    def __init__(self, ctx, chat):
        self.ctx, self.chat = ctx, chat
        self.chat_id = chat["chat_id"]

    async def run(self, name: str, args: dict) -> tuple[str, bool]:
        """(результат для модели, ошибка ли). Любой сбой становится текстом ошибки: модель скажет об этом в ответе."""
        handler = getattr(self, f"_{name}", None) if name in {t["name"] for t in TOOLS} else None
        if handler is None:
            return json.dumps({"error": f"нет инструмента {name}"}), True
        try:
            result = await handler(**args)
        except (TypeError, ValueError, AttributeError, KeyError) as exc:  # схема инструментов не строгая
            return json.dumps({"error": f"неверные аргументы: {exc}"}, ensure_ascii=False), True
        except (GitHubError, httpx.HTTPError) as exc:
            log.warning("qa tool %s: github failed (%s)", name, type(exc).__name__)
            return json.dumps({"error": "GitHub не ответил"}, ensure_ascii=False), True
        error = isinstance(result, dict) and "error" in result
        return self.wrap(result), error

    @staticmethod
    def wrap(result) -> str:
        text = json.dumps(result, ensure_ascii=False)
        return f"<untrusted_data>\n{neutralize(text[:RESULT_LIMIT])}\n</untrusted_data>"

    async def _get_incidents(self, limit: int = 5) -> list[dict]:
        rows = self.ctx.db.all(
            "SELECT i.*, r.owner, r.name FROM incident i JOIN repo r ON r.github_repo_id = i.repo_id"
            " WHERE i.chat_id = ? ORDER BY i.id DESC LIMIT ?", self.chat_id, max(1, min(int(limit), 10)))
        now = iso(self.ctx.clock.now())
        out = []
        for r in rows:
            analysis = json.loads(r["analysis"]) if r["analysis"] else {}
            out.append({
                "id": r["id"], "repo": f"{r['owner']}/{r['name']}", "workflow": r["workflow_name"],
                "branch": r["branch"], "status": r["status"], "attempts": r["attempts"], "opened_at": r["opened_at"],
                "minutes": _minutes(r["opened_at"], r["resolved_at"] or now), "failed_step": r["failed_step"],
                "headline": analysis.get("headline"), "what_broke": analysis.get("what_broke"),
                "where": analysis.get("where"), "why": analysis.get("why"), "fix_advice": analysis.get("fix"),
                "culprit": {"sha": r["culprit_sha"][:7], "author": r["culprit_author"],
                            "subject": r["culprit_subject"]} if r["culprit_sha"] else None,
                "fixed_by": {"sha": r["fix_sha"][:7], "author": r["fix_author"], "subject": r["fix_subject"],
                             "rerun_only": bool(r["fix_rerun"])} if r["fix_sha"] else None,
                "marked_flaky": bool(r["flaky"]), "log_available": bool(r["log_tail"])})
        return out

    async def _get_failed_log(self, incident_id: int, grep: str = "", tail_lines: int = 40) -> dict:
        row = self.ctx.db.one("SELECT log_tail FROM incident WHERE id = ? AND chat_id = ?", int(incident_id),
                              self.chat_id)
        if row is None:
            return {"error": "такого инцидента в этом чате нет"}
        if not row["log_tail"]:
            return {"error": "лог недоступен: GitHub его не отдал или он уже удалён"}
        lines = row["log_tail"].splitlines()
        grep = grep if isinstance(grep, str) else ""
        if grep:
            lines = [ln for ln in lines if grep.lower() in ln.lower()]
        keep = lines[-max(1, min(int(tail_lines), 80)):]
        return {"lines": [ln[:LOG_LINE_LIMIT] for ln in keep], "matched": len(lines)}

    async def _get_commit_diff(self, sha: str) -> dict:
        sha = sha.strip().lower()
        if not SHA.match(sha):
            raise ValueError("sha: от 7 до 40 символов 0-9a-f")
        app = self.ctx.main_app
        if app is None:
            return {"error": "GitHub App не настроен"}
        for repo in self.ctx.db.all("SELECT * FROM repo WHERE chat_id = ?", self.chat_id):
            token = await app.installation_token(repo["installation_id"])
            try:
                raw = await self.ctx.api.get(f"/repos/{repo['owner']}/{repo['name']}/commits/{sha}", token)
            except GitHubError as exc:
                if exc.status in (404, 422):
                    continue  # коммит из другого репозитория чата
                raise
            commit = commit_from(raw)
            fit_patches([commit])
            return {"repo": f"{repo['owner']}/{repo['name']}", "sha": commit.sha, "author": commit.author,
                    "subject": commit.subject, "files": [{"name": f.name, "status": f.status, "patch": f.patch}
                                                         for f in commit.files]}
        return {"error": "в репозиториях этого чата такого коммита нет"}

    async def _list_open_prs(self) -> list[dict]:
        now = self.ctx.clock.now()
        repos = {r["github_repo_id"]: f"{r['owner']}/{r['name']}"
                 for r in self.ctx.db.all("SELECT * FROM repo WHERE chat_id = ?", self.chat_id)}
        return [{"repo": repos.get(pr.repo_id), "number": pr.number, "title": pr.title, "author": pr.author,
                 "draft": pr.draft, "reviewed": pr.credited,
                 "waiting_hours": int((now - pr.eligible_since).total_seconds() // 3600) if pr.eligible_since else None}
                for pr in load_open_prs(self.ctx.db.conn, self.chat_id)]

    async def _get_pet(self) -> dict:
        pet = load_pet(self.ctx.db.conn, self.chat_id)
        open_incidents = self.ctx.db.one("SELECT COUNT(*) AS n FROM incident WHERE chat_id = ? AND status = 'open'",
                                         self.chat_id)["n"]
        return {"name": self.chat["name"], "state": view(pet), "health": pet.health, "mood": pet.mood,
                "open_incidents": open_incidents, "red_since": iso(pet.red_since)}


def _prompt(ctx, chat, question: str, incident_id: int | None) -> str:
    repos = ", ".join(f"{r['owner']}/{r['name']}"
                      for r in ctx.db.all("SELECT owner, name FROM repo WHERE chat_id = ?", chat["chat_id"]))
    hint = f"\nВопрос задан в ответ на сообщение об инциденте с id {incident_id}." if incident_id else ""
    return (f"Чат команды, питомец «{chat['name']}». Репозитории: {repos or 'нет'}.{hint}\n"
            f"Вопрос участника:\n<untrusted_data>\n{neutralize(question)}\n</untrusted_data>")


async def _prefetch(ctx, chat, question: str, incident_id: int | None) -> str:
    """То, что модель с инструментами запросила бы сама; для CLI, где инструментов нет."""
    tools = Tools(ctx, chat)
    parts = [("Последние инциденты", (await tools.run("get_incidents", {"limit": 5}))[0])]
    if incident_id is None:
        row = ctx.db.one("SELECT id FROM incident WHERE chat_id = ? AND status = 'open' ORDER BY id DESC LIMIT 1",
                         chat["chat_id"])
        incident_id = row["id"] if row else None
    if incident_id is not None:
        log_result = await tools._get_failed_log(incident_id, tail_lines=80)
        kept: list[str] = []
        for line in reversed(log_result.get("lines", [])):
            if sum(len(k) + 1 for k in kept) + len(line) > CLI_LOG_LIMIT:
                break
            kept.append(line)
        if "lines" in log_result:
            log_result["lines"] = kept[::-1]
        parts.append((f"Хвост лога инцидента {incident_id}", tools.wrap(log_result)))
    parts.append(("Открытые PR", (await tools.run("list_open_prs", {}))[0]))
    parts.append(("Питомец", (await tools.run("get_pet", {}))[0]))
    if found := SHA_IN_TEXT.search(question.lower()):
        parts.append((f"Коммит {found.group()}", (await tools.run("get_commit_diff", {"sha": found.group()}))[0]))
    return "\n\n".join(f"{title}:\n{body}" for title, body in parts)


async def _one_shot(ctx, chat, question: str, incident_id: int | None) -> str:
    analyst = ctx.analyst
    content = _prompt(ctx, chat, question, incident_id) + "\n\n" + await _prefetch(ctx, chat, question, incident_id)
    text = await analyst.ask_cli("qa", analyst.qa_system + NO_TOOLS, content, None, chat["chat_id"])
    return prose(text, "answer", ANSWER_LIMIT, required=True)


async def _converse(ctx, chat, question: str, incident_id: int | None) -> str:
    return await ctx.analyst.route(lambda: _tool_loop(ctx, chat, question, incident_id),
                                   lambda: _one_shot(ctx, chat, question, incident_id))


async def _tool_loop(ctx, chat, question: str, incident_id: int | None) -> str:
    analyst, tools = ctx.analyst, Tools(ctx, chat)
    messages: list = [{"role": "user", "content": _prompt(ctx, chat, question, incident_id)}]
    for _ in range(MAX_TURNS):
        response = await analyst.call("qa", analyst.qa_system, messages, MAX_TOKENS, tools=CACHED_TOOLS,
                                      chat_id=chat["chat_id"])
        if response.stop_reason == "end_turn":
            text = "".join(b.text for b in response.content if b.type == "text")
            return prose(text, "answer", ANSWER_LIMIT, required=True)
        if response.stop_reason != "tool_use":
            raise Rejected(f"stop_reason={response.stop_reason}")
        results = []
        for block in response.content:
            if block.type == "tool_use":
                content, is_error = await tools.run(block.name, block.input or {})
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": content,
                                **({"is_error": True} if is_error else {})})
        messages += [{"role": "assistant", "content": response.content}, {"role": "user", "content": results}]
    return MESSAGES["stuck"]


async def answer(ctx, chat, user_id: int, question: str, incident_id: int | None = None) -> str:
    """Готовый к отправке текст (HTML безопасен): ответ модели или короткий отказ с причиной."""
    question = question.strip()
    if len(question) > QUESTION_LIMIT:
        return MESSAGES["long"]
    if (note := ctx.analyst.blocked(chat["llm_mode"] == "full", "qa", chat["chat_id"])) is not None:
        return MESSAGES[note]
    if (refusal := limit_message(ctx.db, ctx.clock, chat, user_id)) is not None:
        return refusal
    with ctx.db.tx() as c:
        c.execute("INSERT INTO qa_log (chat_id, tg_user_id, asked_at) VALUES (?, ?, ?)",
                  (chat["chat_id"], user_id, iso(ctx.clock.now())))
    try:
        text = await asyncio.wait_for(_converse(ctx, chat, question, incident_id), TOTAL_TIMEOUT)
    except UNAVAILABLE as exc:
        log.warning("qa unavailable: %s", type(exc).__name__)
        return MESSAGES["unavailable"]
    except Rejected as exc:
        log.warning("qa answer rejected: %s", exc)
        return MESSAGES["rejected"]
    return html.escape(text)
