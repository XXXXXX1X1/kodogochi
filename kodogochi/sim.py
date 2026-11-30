"""Симулятор демо-команды: настоящие коммиты и PR в kodogochi-demo от вымышленных персонажей.

Идентичность одна на всех: демо-App (токен установки, права только на демо-репозиторий). Раз в 10 минут
тик делает не больше одного действия и без ИИ; кнопки «Сломать сборку» и «Починить» применяют сценарий вне очереди.
Состояние лежит в sim_state, поэтому перезапуск ничего не теряет. Telegram здесь только для сообщения владельцу
про паузу; закреп и тишина живут в demo.py.
"""
from __future__ import annotations

import asyncio
import base64
import html
import logging
import math
import random
import sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from aiogram.exceptions import TelegramAPIError

from .clock import iso, parse
from .github import GitHub, GitHubError, RateLimited
from .sim_scenarios import PERSONAS, Edit, Library, Scenario, author_line

log = logging.getLogger("kodogochi.sim")

BREAK_GAP = timedelta(minutes=30)      # между поломками: 40 в сутки, лента демо-группы живая и ночью
FIX_AFTER = timedelta(minutes=10)      # с этого момента чиним с вероятностью FIX_P
FORCE_FIX_AFTER = timedelta(minutes=25)  # тики идут раз в 10 минут: починка не позже ~31-й минуты, раньше смерти на 35-й
FORGOTTEN_FIX_AFTER = timedelta(minutes=45)  # смерть демо-питомца наступает через 35 минут красной сборки
# Сюжеты поломки, порядок важен для розыгрыша. «Забыли»: демо-питомец успевает умереть.
ARC_WEIGHTS = (("plain", 35), ("wrong", 20), ("revert", 10), ("pr", 20), ("forgotten", 15))
WRONG_FORCE_AFTER = timedelta(minutes=15)  # неудачную попытку делаем на тике 10 или 20 минут красного
WRONG_LAST = timedelta(minutes=22)      # позже неудачная попытка не оставила бы времени на настоящую до смерти на 35-й
REAL_FIX_DELAY = (7, 15)               # минут от неудачной попытки до настоящей починки
BREAK_P, FIX_P, CHORE_P = 0.8, 0.5, 0.5
MAX_BREAKS_PER_DAY = 40
MAX_ACTIONS_PER_DAY = 150               # 40 поломок и 40 починок плюс PR и мелочи за сутки
PR_EVERY_TICKS = 6
PR_MERGE_LAG = timedelta(minutes=20)   # после порога ревью: питомец успевает загрустить до слияния
MAX_ERRORS = 3
RATE_FLOOR = 200                       # остаток запросов GitHub, ниже которого ждём
RATE_HOLD = timedelta(minutes=15)
MAX_HOLD = timedelta(hours=1)
CMD_COOLDOWN = timedelta(minutes=5)
BRANCH_TTL = timedelta(days=1)
MERGE_GONE = {404, 405, 409, 422}      # PR уже нельзя влить: забываем его, ветку снесёт уборка


class Refused(Exception):
    """Сейчас нельзя; текст показывается людям."""


class SimError(Exception):
    """Репозиторий разошёлся со сценарием или демо-приложение недоступно."""


def apply_edits(text: str, edits: list[Edit]) -> str:
    """Каждый фрагмент обязан встретиться ровно один раз: иначе правка попала бы не туда."""
    for e in edits:
        if text.count(e.find) != 1:
            raise SimError(f"в {e.path} фрагмент встречается {text.count(e.find)} раз вместо одного")
        text = text.replace(e.find, e.replace)
    return text


class DemoRepo:
    """Contents API и PR демо-репозитория под токеном демо-App."""

    def __init__(self, api: GitHub, token: str, owner: str, name: str, branch: str):
        self.api, self.token, self.branch = api, token, branch
        self.base = f"/repos/{owner}/{name}"

    async def read(self, path: str, ref: str) -> tuple[str, str]:
        data = await self.api.get(f"{self.base}/contents/{path}", self.token, {"ref": ref})
        return base64.b64decode(data["content"]).decode("utf-8"), data["sha"]

    async def commit(self, path: str, text: str, blob: str, branch: str, message: str, persona: str) -> str:
        who = {"name": persona, "email": PERSONAS[persona]}
        data = await self.api.request("PUT", f"{self.base}/contents/{path}", self.token, json={
            "message": message, "content": base64.b64encode(text.encode("utf-8")).decode(), "sha": blob,
            "branch": branch, "author": who, "committer": who})
        return data["commit"]["sha"]

    async def commit_edits(self, edits: tuple[Edit, ...], message: str, persona: str,
                           branch: str | None = None) -> str:
        """Правки одного файла идут одним коммитом, порядок правок внутри файла сохраняется; возвращает SHA последнего."""
        branch = branch or self.branch
        by_path: dict[str, list[Edit]] = {}
        for e in edits:
            by_path.setdefault(e.path, []).append(e)
        sha = ""
        for path, group in by_path.items():
            text, blob = await self.read(path, branch)
            sha = await self.commit(path, apply_edits(text, group), blob, branch, message, persona)
        return sha

    async def append(self, path: str, extra: str, branch: str, message: str, persona: str) -> str:
        text, blob = await self.read(path, branch)
        if text and not text.endswith("\n"):
            text += "\n"
        return await self.commit(path, text + extra, blob, branch, message, persona)

    async def head(self, branch: str) -> str:
        return (await self.api.get(f"{self.base}/git/ref/heads/{branch}", self.token))["object"]["sha"]

    async def create_branch(self, name: str, sha: str) -> None:
        await self.api.post(f"{self.base}/git/refs", self.token, {"ref": f"refs/heads/{name}", "sha": sha})

    async def delete_branch(self, name: str) -> None:
        await self.api.request("DELETE", f"{self.base}/git/refs/heads/{name}", self.token)

    async def open_pr(self, head: str, title: str, body: str) -> int:
        data = await self.api.post(f"{self.base}/pulls", self.token,
                                   {"title": title, "body": body, "head": head, "base": self.branch})
        return data["number"]

    async def merge(self, number: int) -> None:
        await self.api.request("PUT", f"{self.base}/pulls/{number}/merge", self.token,
                               json={"merge_method": "rebase"})  # rebase сохраняет автора-персонажа у коммита


class Sim:
    def __init__(self, ctx, library: Library, rng: random.Random | None = None):
        self.ctx, self.lib = ctx, library
        self.rng = rng or random.Random()
        self.lock = asyncio.Lock()

    # ---------- состояние ----------

    def row(self, chat_id: int) -> sqlite3.Row | None:
        return self.ctx.db.one("SELECT * FROM sim_state WHERE chat_id = ?", chat_id)

    def update(self, chat_id: int, **fields) -> sqlite3.Row:
        marks = ", ".join(f"{k} = ?" for k in fields)
        with self.ctx.db.tx() as c:
            c.execute(f"UPDATE sim_state SET {marks} WHERE chat_id = ?", (*fields.values(), chat_id))
        return self.row(chat_id)

    def start(self, chat_id: int, repo_id: int, installation_id: int) -> None:
        """Включить симулятор для чата. Повторный /demo сохраняет фазу и счётчики."""
        with self.ctx.db.tx() as c:
            c.execute("INSERT INTO sim_state (chat_id, repo_id, installation_id, started_at) VALUES (?, ?, ?, ?)"
                      " ON CONFLICT (chat_id) DO UPDATE SET repo_id = excluded.repo_id,"
                      " installation_id = excluded.installation_id, enabled = 1, paused = 0, errors = 0",
                      (chat_id, repo_id, installation_id, iso(self.ctx.clock.now())))

    def set_enabled(self, chat_id: int, on: bool) -> None:
        self.update(chat_id, enabled=int(on), **({"paused": 0, "errors": 0} if on else {}))

    def _rolled(self, row: sqlite3.Row, now: datetime) -> sqlite3.Row:
        """Счётчики суток идут по местному времени чата."""
        tz = self.ctx.db.one("SELECT tz FROM chat WHERE chat_id = ?", row["chat_id"])["tz"]
        today = now.astimezone(ZoneInfo(tz)).date().isoformat()
        return row if row["day"] == today else self.update(row["chat_id"], day=today, actions=0, breaks=0)

    def _sync(self, row: sqlite3.Row) -> sqlite3.Row:
        """Состояние от прежней библиотеки сценариев. Красный main с неизвестным сценарием не откатываем вслепую:
        репозиторий мог уйти вперёд, и обратные правки легли бы не туда. Помечаем зелёным, чинит человек."""
        known = {s.id for s in self.lib.scenarios}
        changes: dict[str, object] = {}
        if row["phase"] == "broken" and row["scenario_id"] not in known:
            log.warning("sim %s: unknown scenario %s, marking the build green", row["chat_id"], row["scenario_id"])
            changes |= {"phase": "green", "scenario_id": None, "broken_at": None, "forgotten": 0, "arc": None,
                        "wrong_at": None, "fix_due_at": None}
        if row["pr_scenario_id"] and row["pr_scenario_id"] not in known:
            log.warning("sim %s: PR with unknown scenario %s is forgotten", row["chat_id"], row["pr_scenario_id"])
            changes |= {"pr_number": None, "pr_branch": None, "pr_path": None, "pr_opened_at": None,
                        "pr_scenario_id": None}
        return self.update(row["chat_id"], **changes) if changes else row

    @staticmethod
    def _blocked(row: sqlite3.Row, now: datetime) -> str | None:
        if not row["enabled"]:
            return "Симулятор выключен администратором: /sim on."
        if row["paused"]:
            return "Симулятор на паузе после ошибок GitHub, владелец уже знает."
        if row["hold_until"] and parse(row["hold_until"]) > now:
            return "GitHub просит подождать, попробуйте через несколько минут."
        if row["actions"] >= MAX_ACTIONS_PER_DAY:
            return "На сегодня лимит действий симулятора исчерпан."
        return None

    # ---------- действия ----------

    async def _repo(self, row: sqlite3.Row) -> DemoRepo:
        app = self.ctx.apps.get("demo")
        repo = self.ctx.db.one("SELECT owner, name, default_branch FROM repo WHERE github_repo_id = ?",
                               row["repo_id"])
        if app is None or repo is None:
            raise SimError("нет демо-приложения или репозиторий отключён")
        token = await app.installation_token(row["installation_id"])
        return DemoRepo(self.ctx.api, token, repo["owner"], repo["name"], repo["default_branch"])

    def _scenario(self, scenario_id: str | None) -> Scenario | None:
        return next((s for s in self.lib.scenarios if s.id == scenario_id), None)

    def _pick(self, row: sqlite3.Row, arc: str) -> tuple[Scenario, int] | None:
        """Следующий по кругу сценарий, подходящий сюжету и не трогающий файлы открытого PR с поломкой."""
        pending = self._scenario(row["pr_scenario_id"])
        scenarios = self.lib.scenarios
        for step in range(len(scenarios)):
            index = (row["scenario_cursor"] + step) % len(scenarios)
            s = scenarios[index]
            if (arc == "wrong" and not s.wrong_fix) or (arc == "pr" and not s.pr):
                continue
            if pending and s.paths & pending.paths:  # иначе слияние PR упрётся в конфликт или в двойную поломку
                continue
            return s, index
        return None

    def _roll_arc(self, row: sqlite3.Row) -> str:
        """Сюжет новой поломки по весам; недоступные сейчас (нет подходящего сценария, занят слот PR) выпадают."""
        options = [(arc, w) for arc, w in ARC_WEIGHTS
                   if self._pick(row, arc) is not None and not (arc == "pr" and row["pr_number"])]
        if not options:  # _break честно скажет, что подходящего сценария нет
            return "plain"
        roll = self.rng.random() * sum(w for _, w in options)
        for arc, weight in options:
            roll -= weight
            if roll < 0:
                return arc
        return options[-1][0]

    async def _break(self, row: sqlite3.Row, now: datetime, arc: str = "plain") -> str:
        picked = self._pick(row, arc)
        if picked is None:
            raise SimError(f"нет сценария для сюжета {arc}")
        scenario, index = picked
        repo = await self._repo(row)
        sha = await repo.commit_edits(scenario.edits, scenario.message_break, scenario.author_break)
        forgotten = arc == "forgotten"
        self.update(row["chat_id"], phase="broken", scenario_id=scenario.id, broken_at=iso(now),
                    forgotten=int(forgotten), arc="plain" if forgotten else arc, wrong_at=None, fix_due_at=None,
                    last_break_at=iso(now), scenario_cursor=index + 1, breaks=row["breaks"] + 1)
        return (f"Готово: коммит от {html.escape(scenario.author_break)}: «{html.escape(scenario.message_break)}» "
                f"({sha[:7]}). Сборка покраснеет через пару минут, разбор придёт сюда.")

    async def _open_break_pr(self, row: sqlite3.Row, now: datetime) -> str:
        """Поломка через PR: правка лежит в ветке, main покраснеет только после слияния."""
        picked = self._pick(row, "pr")
        if picked is None:
            raise SimError("нет сценария для сюжета pr")
        scenario, index = picked
        branch = f"change/{scenario.id}-{now:%m%d-%H%M}"
        repo = await self._repo(row)
        await repo.create_branch(branch, await repo.head(repo.branch))
        with self.ctx.db.tx() as c:
            c.execute("INSERT INTO sim_branch (chat_id, name, created_at) VALUES (?, ?, ?)",
                      (row["chat_id"], branch, iso(now)))
        await repo.commit_edits(scenario.edits, scenario.message_break, scenario.author_break, branch)
        body = f"{scenario.pr_body}\n\n{author_line(scenario.author_break)}"
        number = await repo.open_pr(branch, scenario.message_break, body)
        self.update(row["chat_id"], pr_number=number, pr_branch=branch, pr_path=scenario.edits[0].path,
                    pr_opened_at=iso(now), ticks_since_pr=0, pr_scenario_id=scenario.id,
                    scenario_cursor=index + 1)
        return f"PR #{number}: {scenario.message_break}"

    async def _wrong_fix(self, row: sqlite3.Row, now: datetime) -> str:
        scenario = self._scenario(row["scenario_id"])
        if scenario is None or scenario.wrong_fix is None:
            raise SimError(f"у сценария {row['scenario_id']} нет неудачной попытки")
        wrong = scenario.wrong_fix
        sha = await (await self._repo(row)).commit_edits(wrong.edits, wrong.message, wrong.author)
        low, high = REAL_FIX_DELAY
        delay = timedelta(minutes=low + (high - low) * self.rng.random())
        self.update(row["chat_id"], wrong_at=iso(now), fix_due_at=iso(now + delay))
        return f"{wrong.author}: {wrong.message} ({sha[:7]}), сборка осталась красной"

    async def _fix(self, row: sqlite3.Row, now: datetime) -> str:
        scenario = self._scenario(row["scenario_id"])
        if scenario is None:
            raise SimError(f"сценарий {row['scenario_id']} пропал из библиотеки")
        message = f'Revert "{scenario.message_break}"' if row["arc"] == "revert" else scenario.message_fix
        repo = await self._repo(row)
        sha = await repo.commit_edits(scenario.fix_edits(bool(row["wrong_at"])), message, scenario.author_fix)
        self.update(row["chat_id"], phase="green", scenario_id=None, broken_at=None, forgotten=0, arc=None,
                    wrong_at=None, fix_due_at=None)
        return (f"Готово: коммит-починка от {html.escape(scenario.author_fix)}: «{html.escape(message)}» "
                f"({sha[:7]}). Через пару минут я обновлю сообщение о поломке.")

    async def _chore(self, row: sqlite3.Row, now: datetime) -> str:
        options = [c for c in self.lib.chores if c.path != row["pr_path"]]  # тот же файл в PR дал бы конфликт
        if not options:
            raise SimError("нет безобидных правок вне файла открытого PR")
        chore = self.rng.choice(options)
        repo = await self._repo(row)
        await repo.append(chore.path, chore.append, repo.branch, chore.message, chore.author)
        return f"{chore.author}: {chore.message}"

    async def _open_pr(self, row: sqlite3.Row, now: datetime) -> str:
        spec = self.rng.choice(self.lib.prs)
        branch = f"{spec.branch}-{now:%m%d-%H%M}"
        repo = await self._repo(row)
        await repo.create_branch(branch, await repo.head(repo.branch))
        with self.ctx.db.tx() as c:
            c.execute("INSERT INTO sim_branch (chat_id, name, created_at) VALUES (?, ?, ?)",
                      (row["chat_id"], branch, iso(now)))
        await repo.append(spec.path, spec.append, branch, spec.title, spec.author)
        body = f"{spec.body}\n\n{author_line(spec.author)}"
        number = await repo.open_pr(branch, spec.title, body)
        self.update(row["chat_id"], pr_number=number, pr_branch=branch, pr_path=spec.path,
                    pr_opened_at=iso(now), ticks_since_pr=0)
        return f"PR #{number}: {spec.title}"

    async def _merge(self, row: sqlite3.Row, now: datetime) -> str:
        number = row["pr_number"]
        forget = {"pr_number": None, "pr_branch": None, "pr_path": None, "pr_opened_at": None,
                  "pr_scenario_id": None}
        try:
            await (await self._repo(row)).merge(number)
        except GitHubError as exc:
            if exc.status in MERGE_GONE:
                self.update(row["chat_id"], **forget)
            raise
        if row["pr_scenario_id"]:  # слияние внесло поломку: main красный
            self.update(row["chat_id"], **forget, phase="broken", scenario_id=row["pr_scenario_id"],
                        broken_at=iso(now), forgotten=0, arc="pr", wrong_at=None, fix_due_at=None,
                        last_break_at=iso(now), breaks=row["breaks"] + 1)
        else:
            self.update(row["chat_id"], **forget)
        return f"PR #{number} принят"

    async def _sweep_branches(self, chat_id: int, now: datetime) -> None:
        """Одна ветка за тик: старше суток и не из открытого PR. Сбой уборки не считается ошибкой симулятора."""
        row = self.row(chat_id)
        stale = self.ctx.db.one(
            "SELECT name FROM sim_branch WHERE chat_id = ? AND created_at < ? AND name IS NOT ? ORDER BY created_at",
            chat_id, iso(now - BRANCH_TTL), row["pr_branch"])
        if stale is None:
            return
        try:
            await (await self._repo(row)).delete_branch(stale["name"])
        except GitHubError as exc:
            if exc.status not in (404, 422):  # 404/422: ветки уже нет
                log.warning("sim %s: branch %s not deleted: %s", chat_id, stale["name"], exc)
                return
        except (httpx.HTTPError, SimError) as exc:
            log.warning("sim %s: branch %s not deleted: %s", chat_id, stale["name"], exc)
            return
        with self.ctx.db.tx() as c:
            c.execute("DELETE FROM sim_branch WHERE chat_id = ? AND name = ?", (chat_id, stale["name"]))

    # ---------- выполнение и предохранители ----------

    async def _run(self, row: sqlite3.Row, name: str, now: datetime, **kwargs: str) -> str | None:
        """Выполнить действие. Ошибки GitHub считаются; третья подряд ставит симулятор на паузу."""
        chat_id = row["chat_id"]
        try:
            text = await getattr(self, f"_{name}")(row, now, **kwargs)
        except RateLimited as exc:
            hold = min(timedelta(seconds=exc.retry_after), MAX_HOLD)
            log.warning("sim %s: rate limited, waiting %s", chat_id, hold)
            self.update(chat_id, hold_until=iso(now + hold))
            return None
        except (GitHubError, httpx.HTTPError, SimError) as exc:
            log.warning("sim %s: %s failed: %s", chat_id, name, exc)
            await self._count_error(chat_id)
            return None
        with self.ctx.db.tx() as c:
            c.execute("UPDATE sim_state SET actions = actions + 1, errors = 0 WHERE chat_id = ?", (chat_id,))
        remaining = self.ctx.api.rate_remaining
        if remaining is not None and remaining < RATE_FLOOR:
            log.warning("sim %s: only %s GitHub requests left, waiting", chat_id, remaining)
            self.update(chat_id, hold_until=iso(now + RATE_HOLD))
        return text

    async def _count_error(self, chat_id: int) -> None:
        row = self.update(chat_id, errors=self.row(chat_id)["errors"] + 1)
        if row["errors"] < MAX_ERRORS:
            return
        self.update(chat_id, paused=1)
        text = ("Симулятор демо встал на паузу: GitHub трижды подряд не принял мои действия. Проверьте демо-приложение "
                "и репозиторий kodogochi-demo, потом напишите /sim on в демо-чате.")
        chat = self.ctx.db.one("SELECT owner_tg_id FROM chat WHERE chat_id = ?", chat_id)
        try:
            await self.ctx.bot.send_message(chat["owner_tg_id"], text)
        except TelegramAPIError:
            log.warning("sim %s: owner did not get the pause notice, writing to the chat", chat_id, exc_info=True)
            await self.ctx.say(chat_id, text)

    # ---------- тик и ручные действия ----------

    def _choose(self, row: sqlite3.Row, now: datetime) -> str | None:
        if row["phase"] == "broken":
            age = now - parse(row["broken_at"])
            if row["forgotten"]:
                return "fix" if age >= FORGOTTEN_FIX_AFTER else None
            forced = age >= FORCE_FIX_AFTER
            if row["arc"] == "wrong":
                if row["wrong_at"]:
                    return "fix" if forced or now >= parse(row["fix_due_at"]) else None
                if age >= WRONG_LAST:  # на второй заход времени нет: чиним по-настоящему, питомец не должен умереть
                    return "fix"
                if age >= WRONG_FORCE_AFTER or (age >= FIX_AFTER and self.rng.random() < FIX_P):
                    return "wrong_fix"
                return None
            return "fix" if forced or (age >= FIX_AFTER and self.rng.random() < FIX_P) else None
        review_wait = timedelta(hours=self.ctx.demo_rules.review_wait_hours)
        if row["pr_number"] and now - parse(row["pr_opened_at"]) >= review_wait + PR_MERGE_LAG:
            return "merge"
        last = parse(row["last_break_at"])
        if ((last is None or now - last >= BREAK_GAP) and row["breaks"] < MAX_BREAKS_PER_DAY
                and self.rng.random() < BREAK_P):
            return "break"
        if not row["pr_number"] and row["ticks_since_pr"] >= PR_EVERY_TICKS:
            return "open_pr"
        return "chore" if self.rng.random() < CHORE_P else None

    async def tick(self, chat_id: int) -> str | None:
        """Одно действие за тик. Возвращает его имя (break, open_break_pr, wrong_fix, fix, merge, open_pr, chore) или None."""
        async with self.lock:
            row = self.row(chat_id)
            if row is None or not row["enabled"] or row["paused"]:
                return None
            now = self.ctx.clock.now()
            self.ctx.db.set_meta("last_sim_tick_at", iso(now))
            row = self._sync(self._rolled(row, now))
            if not row["pr_number"]:
                row = self.update(chat_id, ticks_since_pr=row["ticks_since_pr"] + 1)
            done = None
            if self._blocked(row, now) is None:
                name = self._choose(row, now)
                kwargs = {}
                if name == "break":  # кнопка «Сломать» людей всегда plain: сюжет разыгрывает только тик
                    arc = self._roll_arc(row)
                    name, kwargs = ("open_break_pr", {}) if arc == "pr" else (name, {"arc": arc})
                if name and await self._run(row, name, now, **kwargs) is not None:
                    log.info("sim %s: %s", chat_id, name)
                    done = name
            await self._sweep_branches(chat_id, now)
            return done

    async def kickoff(self, chat_id: int) -> bool:
        """Первая поломка сразу после /demo: в только что открытом демо-чате не должно быть тишины."""
        async with self.lock:
            row = self.row(chat_id)
            if row is None or row["phase"] != "green":
                return False
            return await self._run(row, "break", self.ctx.clock.now()) is not None

    async def manual(self, chat_id: int, name: str) -> str:
        """Кнопка или команда /break, /fix. Ответ показывается человеку; Refused: «сейчас нельзя»."""
        async with self.lock:
            row = self.row(chat_id)
            if row is None:
                raise Refused("Это работает только в демо-чате.")
            now = self.ctx.clock.now()
            row = self._sync(self._rolled(row, now))
            if reason := self._blocked(row, now):
                raise Refused(reason)
            if name == "break" and row["phase"] != "green":
                raise Refused("Сборка уже сломана. Нажмите «Починить» или напишите /fix.")
            if name == "fix" and row["phase"] != "broken":
                raise Refused("Чинить нечего, сборка зелёная. Сломать: кнопка «Сломать сборку» или /break.")
            if name == "break" and row["breaks"] >= MAX_BREAKS_PER_DAY:  # паузу BREAK_GAP держит только тик
                raise Refused("На сегодня лимит поломок исчерпан, завтра можно снова.")
            if row["last_cmd_at"] and now - parse(row["last_cmd_at"]) < CMD_COOLDOWN:
                wait = CMD_COOLDOWN - (now - parse(row["last_cmd_at"]))
                raise Refused("Кнопки отдыхают: после «Сломать» и «Починить» общая пауза 5 минут. "
                              f"Подождите ещё {math.ceil(wait.total_seconds() / 60)} мин.")
            text = await self._run(row, name, now)
            if text is None:
                raise Refused("GitHub сейчас не принял коммит. Попробуйте через несколько минут.")
            self.update(chat_id, last_cmd_at=iso(now))  # пауза только после удавшегося действия
            return text
