"""Жизненный цикл инцидента в Telegram: «смотрю лог» → разбор → правки → «починили».

Вебхук только меняет базу (incident_db) и будит этот сервис. Дальше работает фоновая задача на инцидент:
она сравнивает rev и shown_rev и доводит сообщение до актуального вида. Поэтому после перезапуска или
сбоя Telegram ничего не теряется: следующий проход дорисует недостающее. Модель и GitHub медленные,
потому один инцидент не блокирует другие.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from datetime import datetime, timedelta

import httpx
from aiogram.exceptions import (TelegramBadRequest, TelegramForbiddenError, TelegramMigrateToChat,
                                TelegramNetworkError, TelegramRetryAfter, TelegramServerError)

from . import engine, incident_db, render
from .clock import iso, parse
from .analyst import Outcome
from .context import IncidentContext, collect, commit_from, fit_patches
from .db import load_pet, migrate_chat
from .github import GitHubError

log = logging.getLogger("kodogochi.incidents")

EDIT_GAP = 3.0           # секунд между правками в одном чате
SWEEP_SECONDS = 15.0
RETRY_AFTER = timedelta(seconds=60)
MAX_ANALYSES = 3         # разборов на один инцидент: дальше повторные падения только считаются
COLLECT_TIMEOUT = 30.0
ANALYSIS_DEADLINE = 125.0  # сбор контекста (до 30 с) и ответ модели вместе; на CLI разбор ждёт до 90 с, на API 45 с
ENRICH_DEADLINE = timedelta(hours=1)  # дольше не пытаемся узнать автора починки: коммит могли удалить
NOT_FOUND = ("message to edit not found", "message can't be edited", "MESSAGE_ID_INVALID")


class IncidentService:
    def __init__(self, ctx):
        self.ctx = ctx
        self._wake = asyncio.Event()
        self._tasks: dict[int, asyncio.Task] = {}
        self._failed: dict[int, datetime] = {}
        self._gates: dict[int, asyncio.Lock] = {}
        self._last_edit: dict[int, datetime] = {}
        self.sleep = asyncio.sleep

    # ---------- запуск ----------

    def wake(self) -> None:
        self._wake.set()

    async def run_forever(self) -> None:
        while True:
            try:
                await self.sweep()
            except sqlite3.Error:
                log.exception("incident sweep failed")
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), SWEEP_SECONDS)
            except asyncio.TimeoutError:
                pass

    async def sweep(self) -> None:
        now = self.ctx.clock.now()
        for iid in incident_db.dirty_ids(self.ctx.db.conn):
            if iid in self._tasks:
                continue
            if (failed := self._failed.get(iid)) is not None and now - failed < RETRY_AFTER:
                continue
            task = asyncio.create_task(self._process(iid))
            self._tasks[iid] = task
            task.add_done_callback(lambda t, i=iid: self._finished(i, t))

    def _finished(self, iid: int, task: asyncio.Task) -> None:
        self._tasks.pop(iid, None)
        if not task.cancelled() and task.exception() is not None:
            log.error("incident %s failed", iid, exc_info=task.exception())
            self._failed[iid] = self.ctx.clock.now()

    async def drain(self) -> None:
        """Довести всё до конца (тесты и остановка)."""
        await self.sweep()
        while self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)
            await self.sweep()

    async def _process(self, iid: int) -> None:
        while (row := self._row(iid)) is not None and row["rev"] > row["shown_rev"]:
            done = await self._pass(row)
            if done is None:
                return  # чат недоступен: изменение не считается доставленным, вернёмся, когда чат разблокируют
            if not done:
                self._failed[iid] = self.ctx.clock.now()
                return
            with self.ctx.db.tx() as c:
                c.execute("UPDATE incident SET shown_rev = ? WHERE id = ?", (row["rev"], iid))
            self._failed.pop(iid, None)

    # ---------- данные ----------

    def _row(self, iid: int) -> sqlite3.Row | None:
        return self.ctx.db.one("SELECT * FROM incident WHERE id = ?", iid)

    def _update(self, iid: int, **fields) -> None:
        marks = ", ".join(f"{k} = ?" for k in fields)
        with self.ctx.db.tx() as c:
            c.execute(f"UPDATE incident SET {marks} WHERE id = ?", (*fields.values(), iid))

    def _person(self, chat_id: int, name: str | None) -> str:
        return render.person(name or "кто-то", self.ctx.db.member(chat_id, name) if name else None)

    @staticmethod
    def _repo_url(repo: sqlite3.Row) -> str:
        return f"https://github.com/{repo['owner']}/{repo['name']}"

    def _ref(self, chat_id: int, repo: sqlite3.Row, sha: str | None, author: str | None, subject: str | None):
        if not sha:
            return None
        return render.Ref(sha, self._person(chat_id, author), subject or "", f"{self._repo_url(repo)}/commit/{sha}")

    def _view(self, row: sqlite3.Row, chat: sqlite3.Row, repo: sqlite3.Row) -> render.View:
        pet = load_pet(self.ctx.db.conn, chat["chat_id"])
        facts = json.loads(row["facts"] or "{}")
        chat_id = chat["chat_id"]
        recent = [render.Ref(c["sha"], self._person(chat_id, c["author"]), c["subject"], c["url"])
                  for c in facts.get("recent", [])]
        base_url = self._repo_url(repo)
        compare = f"{base_url}/compare/{facts['base_sha']}...{row['head_sha']}" if facts.get("base_sha") else None
        culprit = self._ref(chat_id, repo, row["culprit_sha"], row["culprit_author"], row["culprit_subject"])
        fixing = row["fixing_by"].split("|", 1)[1] if row["fixing_by"] else None
        end = parse(row["resolved_at"]) if row["resolved_at"] else self.ctx.clock.now()
        minutes = int((end - parse(row["opened_at"])).total_seconds() // 60)
        still_red = self.ctx.db.one("SELECT COUNT(*) n FROM incident WHERE chat_id = ? AND status = 'open'"
                                    " AND flaky = 0 AND id != ?", chat_id, row["id"])["n"]
        return render.View(
            id=row["id"], pet=chat["name"], health=pet.health, dead=pet.dead,
            repo=f"{repo['owner']}/{repo['name']}", workflow=row["workflow_name"], branch=row["branch"],
            attempts=row["attempts"], job=row["job_name"], step=row["failed_step"],
            analysis=json.loads(row["analysis"]) if row["analysis"] else None, note=row["analysis_note"],
            error_line=facts.get("error_line", ""), location=facts.get("location"),
            log_available=facts.get("log_available", True), has_log=bool(row["log_tail"]), recent=recent,
            culprit=culprit, fixing_by=render.E(fixing) if fixing else None, flaky_marked=bool(row["flaky"]),
            run_url=row["run_url"],
            diff_url=(culprit.url if culprit else compare or f"{base_url}/commit/{row['head_sha']}"),
            minutes=minutes, fix=self._ref(chat_id, repo, row["fix_sha"], row["fix_author"], row["fix_subject"]),
            rerun=bool(row["fix_rerun"]), rerun_attempt=row["fix_run_attempt"], revived=bool(row["revived"]),
            still_red=still_red)

    # ---------- проход ----------

    def _skipped(self, chat_id: int) -> bool | None:
        """Telegram отказал без повтора. Чат закрыт для бота: None, изменение не потеряем; иначе пропускаем его."""
        chat = self.ctx.db.one("SELECT delivery_blocked FROM chat WHERE chat_id = ?", chat_id)
        return None if chat is not None and chat["delivery_blocked"] else True

    async def _pass(self, row: sqlite3.Row) -> bool | None:
        """Приводит сообщение к состоянию базы. True: готово; False: Telegram или GitHub недоступны, повторим
        позже; None: чат не принимает сообщения, ничего не меняем."""
        ctx = self.ctx
        chat = ctx.db.one("SELECT * FROM chat WHERE chat_id = ?", row["chat_id"])
        repo = ctx.db.one("SELECT * FROM repo WHERE github_repo_id = ?", row["repo_id"])
        if ctx.bot is None or chat is None or repo is None:
            return True
        if chat["status"] != "active" or chat["delivery_blocked"]:
            return None
        if row["tg_message_id"] is None:
            if row["status"] == "resolved":
                return True  # никто не видел падения, нечего «закрывать»
            if await self._send_first(row, chat) == "retry":
                return False
            row = self._row(row["id"])
            if row["tg_message_id"] is None:
                return self._skipped(chat["chat_id"])
        if row["status"] == "open":
            if row["analyzed_key"] != f"{row['run_id']}:{row['run_attempt']}":
                await self._analyze(row, chat, repo)
                row = self._row(row["id"])
            if row["status"] == "open":
                return await self._show(row, chat, repo, render.open_card)
        enriched = await self._enrich_fix(row, chat, repo)
        row = self._row(row["id"])
        shown = await self._show(row, chat, repo, render.resolved_card)
        if not shown:
            return shown
        if not enriched:
            return False  # автора починки узнаем при повторе, «что изменилось» не шлём без него
        return await self._send_changed(row, chat)

    async def _send_first(self, row: sqlite3.Row, chat: sqlite3.Row) -> str:
        status, sent = await self._tg(chat["chat_id"], lambda: self.ctx.avatars.send(
            self.ctx.bot, chat["chat_id"], "thinking", render.thinking(chat["name"])))
        if status == "ok":
            self._update(row["id"], tg_message_id=sent[0], has_photo=int(sent[1]), avatar="thinking")
        return status

    async def _show(self, row: sqlite3.Row, chat: sqlite3.Row, repo: sqlite3.Row, build) -> bool | None:
        card = build(self._view(row, chat, repo))
        await self._gate(chat["chat_id"])
        status, has_photo = await self._tg(chat["chat_id"], lambda: self.ctx.avatars.edit(
            self.ctx.bot, chat["chat_id"], row["tg_message_id"], bool(row["has_photo"]), row["avatar"], card.avatar,
            card.caption, card.markup))
        if status == "gone":
            self._update(row["id"], tg_message_id=None, has_photo=0)  # сообщение удалили: заведём новое
            return False
        if status == "ok":  # has_photo пуст, если Telegram ответил «не изменилось»
            self._update(row["id"], has_photo=row["has_photo"] if has_photo is None else int(has_photo),
                         avatar=card.avatar)
            return True
        return self._skipped(chat["chat_id"]) if status == "skip" else False

    async def _gate(self, chat_id: int) -> None:
        async with self._gates.setdefault(chat_id, asyncio.Lock()):
            last = self._last_edit.get(chat_id)
            if last is not None:
                wait = EDIT_GAP - (self.ctx.clock.now() - last).total_seconds()
                if wait > 0:
                    await self.sleep(wait)
            self._last_edit[chat_id] = self.ctx.clock.now()

    async def _tg(self, chat_id: int, op):
        """Вызов Telegram. ok: готово; gone: сообщения нет; skip: повтор бессмысленен; retry: попробуем позже."""
        for attempt in (1, 2):
            try:
                return "ok", await op()
            except TelegramRetryAfter as exc:
                if attempt == 2:
                    return "retry", None
                await self.sleep(min(exc.retry_after, 30))
            except TelegramMigrateToChat as exc:
                with self.ctx.db.tx() as c:
                    migrate_chat(c, chat_id, exc.migrate_to_chat_id)
                return "retry", None
            except TelegramForbiddenError:
                log.warning("chat %s: bot has no access, incidents paused", chat_id)
                with self.ctx.db.tx() as c:
                    c.execute("UPDATE chat SET delivery_blocked = 1 WHERE chat_id = ?", (chat_id,))
                return "skip", None
            except TelegramBadRequest as exc:
                if "not modified" in str(exc):
                    return "ok", None
                if any(text in str(exc) for text in NOT_FOUND):
                    return "gone", None
                log.error("chat %s: telegram rejected incident message: %s", chat_id, exc)
                return "skip", None
            except (TelegramNetworkError, TelegramServerError, TimeoutError, OSError):
                log.warning("chat %s: telegram unreachable", chat_id)
                return "retry", None
        return "retry", None

    # ---------- разбор ----------

    async def _analyze(self, row: sqlite3.Row, chat: sqlite3.Row, repo: sqlite3.Row) -> None:
        ctx = self.ctx
        key = f"{row['run_id']}:{row['run_attempt']}"
        if row["analyses"] >= MAX_ANALYSES:
            self._update(row["id"], analyzed_key=key)  # повторные падения считаем, но не разбираем заново
            return
        base = incident_db.last_green(ctx.db.conn, repo["github_repo_id"], row["workflow_id"], row["run_number"],
                                      row["run_attempt"])
        label = f"{repo['owner']}/{repo['name']}"
        collected: list[IncidentContext] = []

        async def work() -> Outcome:
            collected.append(await self._collect(row, repo, base))
            return await ctx.analyst.analyze(
                collected[0], repo=label, workflow=row["workflow_name"], branch=row["branch"],
                head_sha=row["head_sha"], attempts=row["attempts"], allowed=chat["llm_mode"] == "full",
                chat_id=chat["chat_id"])

        try:
            outcome = await asyncio.wait_for(work(), ANALYSIS_DEADLINE)
        except asyncio.TimeoutError:
            log.warning("incident %s: analysis deadline", row["id"])
            outcome = Outcome(None, "unavailable")
        ictx = collected[0] if collected else IncidentContext(notes=["context: timeout"])
        analysis = outcome.analysis
        culprit = next((c for c in ictx.commits if analysis and c.sha == analysis.culprit_sha), None)
        facts = {"error_line": ictx.error_line, "location": (analysis.where if analysis else None) or ictx.location,
                 "log_available": ictx.log_available, "base_sha": ictx.base_sha, "head_sha": row["head_sha"],
                 "recent": [{"sha": c.sha, "author": c.author, "subject": c.subject, "url": c.url}
                            for c in ictx.commits[-3:]]}
        fields = {
            "job_name": ictx.job_name, "failed_step": ictx.failed_step, "category": analysis and analysis.category,
            "analysis": analysis.model_dump_json() if analysis else None, "analysis_note": outcome.note,
            "log_tail": ictx.log if ictx.log_available else None,
            "culprit_sha": culprit.sha if culprit else None, "culprit_author": culprit.author if culprit else None,
            "culprit_subject": culprit.subject if culprit else None}
        previous = json.loads(row["facts"] or "{}")
        if analysis is None and row["analysis"] and previous.get("head_sha") == row["head_sha"]:
            # Повторный запуск того же коммита не дал разбора (лимит, сбой GitHub): хорошее не затираем.
            fields = {k: v for k, v in fields.items() if v is not None and k != "analysis_note"}
            facts = previous
        tried = analysis is not None or outcome.note in ("unavailable", "rejected")
        self._update(row["id"], analyzed_key=key, analyses=row["analyses"] + int(tried),
                     facts=json.dumps(facts, ensure_ascii=False), **fields)

    async def _collect(self, row: sqlite3.Row, repo: sqlite3.Row, base: str | None) -> IncidentContext:
        app = self.ctx.main_app
        if app is None:
            return IncidentContext(notes=["app: не настроено"])
        try:
            token = await app.installation_token(repo["installation_id"])
            return await asyncio.wait_for(
                collect(self.ctx.api, token, repo["owner"], repo["name"], run_id=row["run_id"],
                        head_sha=row["head_sha"], workflow_id=row["workflow_id"], branch=row["branch"],
                        base_sha=base), COLLECT_TIMEOUT)
        except (GitHubError, httpx.HTTPError, asyncio.TimeoutError) as exc:
            log.warning("incident %s: context unavailable (%s)", row["id"], type(exc).__name__)
            return IncidentContext(notes=[f"context: {type(exc).__name__}"])

    async def close_unplugged(self, repo_ids: list[int]) -> None:
        """Репозиторий отключают, и вместе с ним из базы уйдут открытые инциденты: правим их сообщения заранее."""
        if self.ctx.bot is None or not repo_ids:
            return
        marks = ", ".join("?" * len(repo_ids))
        rows = self.ctx.db.all(
            "SELECT i.*, c.name pet, r.owner, r.name repo_name FROM incident i JOIN chat c ON c.chat_id = i.chat_id"
            f" JOIN repo r ON r.github_repo_id = i.repo_id WHERE i.repo_id IN ({marks}) AND i.status = 'open'"
            " AND i.tg_message_id IS NOT NULL", *repo_ids)
        for row in rows:
            text = render.unplugged(row["pet"], f"{row['owner']}/{row['repo_name']}")
            await self._gate(row["chat_id"])
            await self._tg(row["chat_id"], lambda: self.ctx.avatars.edit(
                self.ctx.bot, row["chat_id"], row["tg_message_id"], bool(row["has_photo"]), row["avatar"],
                row["avatar"], text, None))

    # ---------- починка ----------

    async def _enrich_fix(self, row: sqlite3.Row, chat: sqlite3.Row, repo: sqlite3.Row) -> bool:
        """Автор и дифф коммита, после которого стало зелёно, и фраза «что изменилось». False: GitHub не ответил,
        повторим; через ENRICH_DEADLINE после закрытия сдаёмся и остаёмся с тем, что пришло в вебхуке."""
        if row["fix_resolved"] or row["fix_rerun"]:
            return True
        fields: dict = {}
        app = self.ctx.main_app
        try:
            if app is None:
                raise GitHubError(503, "app not configured")
            token = await app.installation_token(repo["installation_id"])
            raw = await self.ctx.api.get(f"/repos/{repo['owner']}/{repo['name']}/commits/{row['fix_sha']}", token)
            commit = commit_from(raw)
            fit_patches([commit])
            fields.update(fix_author=commit.author, fix_subject=commit.subject)
            fields["changed_text"] = await self.ctx.analyst.summarize_fix(
                commit.subject, IncidentContext(commits=[commit]), allowed=chat["llm_mode"] == "full",
                chat_id=chat["chat_id"])
        except (GitHubError, httpx.HTTPError) as exc:
            log.warning("incident %s: fix commit unavailable (%s)", row["id"], type(exc).__name__)
            gone = isinstance(exc, GitHubError) and exc.status in (404, 410, 422)  # коммита больше нет
            if not gone and self.ctx.clock.now() - parse(row["resolved_at"]) < ENRICH_DEADLINE:
                return False
            fields = {}
        self._update(row["id"], fix_resolved=1, **fields)
        return True

    async def _send_changed(self, row: sqlite3.Row, chat: sqlite3.Row) -> bool | None:
        if row["fix_rerun"] or row["changed_sent"]:
            return True
        text = row["changed_text"] or row["fix_subject"]
        if not text:
            self._update(row["id"], changed_sent=1)
            return True
        message = render.changed_reply(text, from_commit=not row["changed_text"])
        status, _ = await self._tg(chat["chat_id"], lambda: self.ctx.bot.send_message(
            chat["chat_id"], message, reply_to_message_id=row["tg_message_id"]))
        if status == "retry":
            return False
        if status == "skip" and (blocked := self._skipped(chat["chat_id"])) is None:
            return blocked
        self._update(row["id"], changed_sent=1)
        return True

    # ---------- кнопки ----------

    def log_text(self, iid: int, chat_id: int) -> str | None:
        row = self._row(iid)
        if row is None or row["chat_id"] != chat_id or not row["log_tail"]:
            return None
        return render.log_message(row["log_tail"], row["run_url"])

    def mark_fixing(self, iid: int, chat_id: int, user_id: int, name: str) -> str | None:
        """«Я чиню»: отметка в подписи; повторное нажатие тем же человеком снимает её. None: инцидент закрыт."""
        row = self._row(iid)
        if row is None or row["chat_id"] != chat_id or row["status"] != "open":
            return None
        mine = row["fixing_by"] and row["fixing_by"].split("|", 1)[0] == str(user_id)
        value = None if mine else f"{user_id}|{name[:32]}"
        with self.ctx.db.tx() as c:
            c.execute("UPDATE incident SET fixing_by = ?, rev = rev + 1 WHERE id = ?", (value, iid))
        self.wake()
        return "Отметку сняли" if mine else "Записал: чинишь ты"

    def mark_flaky(self, iid: int, chat_id: int) -> str | None:
        """«Флак»: красный workflow перестаёт уменьшать здоровье; повторное нажатие возвращает всё как было."""
        row = self._row(iid)
        if row is None or row["chat_id"] != chat_id or row["status"] != "open":
            return None
        flaky = not row["flaky"]
        now = self.ctx.clock.now()
        with self.ctx.db.tx() as c:
            c.execute("UPDATE incident SET flaky = ?, rev = rev + 1 WHERE id = ?", (int(flaky), iid))
            engine.resync_pet(c, chat_id, f"flaky:{iid}:{iso(now)}:{int(flaky)}", now)
        self.wake()
        return "Отметил как флак, здоровье не трогаю" if flaky else "Флак снят, считаю как обычно"
