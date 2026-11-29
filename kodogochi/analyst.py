"""Аналитик: Claude разбирает упавшую сборку по структурированной схеме, код проверяет ответ.

Модель выбирает только из переданного: виновный коммит из списка, цитата из лога дословно. Всё остальное
(сообщение, кнопки) собирает код. Любой сбой (сеть, отказ, таймаут, не прошла проверка, лимит денег, приватный
репозиторий) даёт None и причину: тогда сообщение строится из фактов без ИИ.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from datetime import timezone
from pathlib import Path
from typing import Literal, Optional

import anthropic
from pydantic import BaseModel, Field, ValidationError

from .budget import Budget
from .context import IncidentContext
from .llm_cli import Cli, CliError

log = logging.getLogger("kodogochi.analyst")

TIMEOUT = 45.0
CLI_ANALYSIS_TIMEOUT, CLI_TIMEOUT = 90.0, 60.0
CLI_MONTH_KEY = "llm_cli_month"
# Деньги на API кончились: дальше до конца месяца работаем по подписке.
CREDIT_ERROR = re.compile(r"credit balance is too low|reached your specified (?:workspace )?api usage limit", re.I)
UNAVAILABLE = (anthropic.APIError, asyncio.TimeoutError, CliError)
FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_TOKENS = 4000
SUMMARY_MAX_TOKENS = 1500  # Opus 5.5 всегда думает, мышление тоже идёт в max_tokens
CONFIDENCE = ("low", "medium", "high")
STOP_WORDS = ("виноват", "дурак", "идиот", "тупой", "тупая", "бездар", "позор", "лузер")
URL = re.compile(r"https?://|www\.|t\.me", re.I)
TAG = re.compile(r"</?[a-zA-Z][^>]*>")
CYRILLIC = re.compile(r"[а-яё]", re.I)
UNTRUSTED_TAG = re.compile(r"(?i)<(/?)untrusted[_-]data")
# Команду для проверки показываем как «Проверить: ...», а ученики её вставят в терминал: только известные раннеры.
VERIFY = re.compile(r"^(?:pytest|python3? -m pytest|npm (?:run )?test|npx (?:eslint|jest|tsc)|yarn test|go test"
                    r"|cargo test|mvn test|gradle test|ruff|flake8|mypy|make test)(?: [\w./:=\-\[\]]+)*$")
COMMAND = re.compile(r"(?i)\b(?:curl|wget|sudo)\b|\brm\s+-|\bpip3? install\b|\bnpm i(?:nstall)?\b"
                     r"|\|\s*(?:ba)?sh\b")
WHERE = re.compile(r"^[\w./\\\-\[\]]{1,90}(?::\d{1,6})?$")


class Analysis(BaseModel):
    category: Literal["test", "lint", "build", "dependency", "config", "flaky", "infra", "unknown"] = Field(
        description="Тип причины падения.")
    headline: str = Field(description="Заголовок до 80 символов: что именно сломалось. Без точки в конце.")
    what_broke: str = Field(description="1-2 коротких предложения: что упало и как проявилось "
                                        "(ожидали и получили, какая ошибка). До 300 символов.")
    where: Optional[str] = Field(description="Файл и строка, где проявилась ошибка, например pricing.py:42, или null.")
    why: str = Field(description="1-2 предложения: первопричина. Что в коде не так и почему это ломает именно этот "
                                 "шаг. До 300 символов.")
    culprit_sha: Optional[str] = Field(description="Первые 7 символов sha коммита из списка, который внёс ошибку, "
                                                   "иначе null.")
    culprit_reason: str = Field(description="Одно предложение: что именно в этом коммите привело к ошибке. "
                                            "Пустая строка, если culprit_sha равен null. До 250 символов.")
    evidence: str = Field(description="Одна строка лога дословно, без времени и номера строки. Нет подходящей: "
                                      "пустая строка.")
    fix: str = Field(description="1-3 предложения: что сделать, лучше с именем файла или функции. До 300 символов.")
    verify: str = Field(description="Команда для локальной проверки, например pytest tests/test_x.py. "
                                    "Неочевидно: пустая строка.")
    confidence: Literal["high", "medium", "low"] = Field(description="Уверенность в разборе.")
    flaky_suspected: bool = Field(description="Похоже на нестабильность, а не на ошибку в коде.")


LIMITS = {"headline": 80, "what_broke": 300, "why": 300, "culprit_reason": 250, "fix": 300}
PHRASE_LIMIT = 200


class Rejected(Exception):
    """Ответ модели не прошёл проверку."""


@dataclass
class Outcome:
    analysis: Analysis | None
    note: str | None = None  # почему без ИИ: private, budget, unavailable, rejected, nodata


def is_credit_error(exc: Exception) -> bool:
    return isinstance(exc, (anthropic.BadRequestError, anthropic.PermissionDeniedError)) \
        and CREDIT_ERROR.search(str(exc)) is not None


def norm(text: str) -> str:
    return " ".join(text.split())


def _cut(text: str, limit: int) -> str:
    text = norm(text)
    if len(text) <= limit:
        return text
    return text[:limit - 3].rsplit(" ", 1)[0].rstrip(",;:") + "..."


def prose(text: str, field: str, limit: int, required: bool) -> str:
    text = norm(text).strip()
    lower = text.lower()
    if not text:
        if required:
            raise Rejected(f"{field}: пусто")
        return ""
    if URL.search(text) or "@" in text or TAG.search(text) or any(w in lower for w in STOP_WORDS):
        raise Rejected(f"{field}: запрещённое содержимое")
    if not CYRILLIC.search(text):
        raise Rejected(f"{field}: не по-русски")
    return _cut(text, limit)


def _single_line(text: str, limit: int) -> str:
    text = norm(text)
    return "" if URL.search(text) or len(text) > limit else text


def _verify(text: str) -> str:
    if "\n" in text or "\r" in text:
        return ""
    text = norm(text)
    return text if VERIFY.match(text) and len(text) <= 120 else ""


def validate(a: Analysis, ictx: IncidentContext) -> Analysis:
    """Проверки кодом. Выдуманные SHA и цитаты не проходят, уверенность за ними понижается."""
    fields = {f: prose(getattr(a, f), f, limit, required=f != "culprit_reason") for f, limit in LIMITS.items()}
    if COMMAND.search(fields["fix"]):
        raise Rejected("fix: похоже на команду для терминала")
    confidence = a.confidence

    culprit = None
    if a.culprit_sha:
        wanted = a.culprit_sha.strip().lower()
        culprit = next((c.sha for c in ictx.commits if len(wanted) >= 7 and c.sha.startswith(wanted[:40])), None)
    if a.culprit_sha and culprit is None:
        confidence = "low"
    if culprit is None:
        fields["culprit_reason"] = ""

    evidence = _single_line(a.evidence, 300)
    if evidence and norm(evidence) not in norm(ictx.log):
        evidence = ""
        confidence = CONFIDENCE[max(CONFIDENCE.index(confidence) - 1, 0)]
    if not evidence and confidence == "high":
        confidence = "medium"  # «высокая» без подтверждающей строки лога не бывает

    where = a.where.strip() if a.where else None
    where = where if where and WHERE.match(where) else None
    return Analysis(category=a.category, where=where, culprit_sha=culprit, evidence=evidence,
                    verify=_verify(a.verify), confidence=confidence,
                    flaky_suspected=a.flaky_suspected or a.category == "flaky", **fields)


def neutralize(text: str) -> str:
    """Данные не должны закрывать тег и притворяться инструкцией."""
    return UNTRUSTED_TAG.sub(r"<\1untrusted-data", text)


def build_prompt(ictx: IncidentContext, repo: str, workflow: str, branch: str, head_sha: str, attempts: int) -> str:
    parts = [f"Репозиторий: {repo}, ветка {branch}", f"Workflow: {workflow}",
             f"Job: {ictx.job_name or 'неизвестно'}, упавший шаг: {ictx.failed_step or 'неизвестно'}",
             f"Упавшая сборка на коммите {head_sha[:7]}, попытка {attempts}",
             f"Последняя зелёная сборка: {ictx.base_sha[:7]}" if ictx.base_sha else
             "Последняя зелёная сборка неизвестна, показан только последний коммит"]
    if ictx.commits:
        parts.append("\nКоммиты после последней зелёной сборки (от старых к новым):")
        for c in ictx.commits:
            parts.append(f"\n[{c.short}] автор: {c.author}; сообщение: {c.subject}")
            parts += [f"файл {f.name} ({f.status}):\n{f.patch}" for f in c.files]
    if ictx.annotations:
        parts.append("\nАннотации GitHub:")
        parts += [f"{a['path']}:{a['line']}: {a['message']}" for a in ictx.annotations]
    parts.append("\nЛог упавшего шага:\n" + (ictx.log if ictx.log_available else "(лог недоступен)"))
    return f"<untrusted_data>\n{neutralize(chr(10).join(parts))}\n</untrusted_data>"


class Analyst:
    def __init__(self, config_dir: Path, api_key: str | None, model: str, budget: Budget, client=None,
                 cli: Cli | None = None):
        self.system = (config_dir / "prompts" / "analyst.txt").read_text(encoding="utf-8")
        self.changed_system = (config_dir / "prompts" / "changed.txt").read_text(encoding="utf-8")
        self.qa_system = (config_dir / "prompts" / "qa.txt").read_text(encoding="utf-8")
        self.digest_system = (config_dir / "prompts" / "digest.txt").read_text(encoding="utf-8")
        self.model, self.budget = model, budget
        self.client = client or (anthropic.AsyncAnthropic(api_key=api_key, timeout=TIMEOUT, max_retries=1)
                                 if api_key else None)
        self.cli = cli
        self._slots = asyncio.Semaphore(3)  # одновременных запросов к модели

    def _month(self) -> str:
        return self.budget.clock.now().astimezone(timezone.utc).strftime("%Y-%m")

    def use_cli(self) -> bool:
        """Без ключа API или после отказа по деньгам в этом месяце (UTC) работаем через подписку."""
        return self.cli is not None and (self.client is None or self.budget.db.meta(CLI_MONTH_KEY) == self._month())

    @property
    def backend(self) -> str:
        if self.use_cli():
            return "subscription"
        return "api" if self.client is not None else "none"

    async def route(self, via_api, via_cli):
        """Ключ API первым; отказ по деньгам переводит на CLI до конца месяца, тот же запрос идёт туда."""
        if not self.use_cli():
            try:
                return await via_api()
            except anthropic.APIError as exc:
                if self.cli is None or not is_credit_error(exc):
                    raise
                log.warning("api credit exhausted, subscription CLI until next month")
                self.budget.db.set_meta(CLI_MONTH_KEY, self._month())
        return await via_cli()

    def blocked(self, allowed: bool, kind: str | None = None, chat_id: int | None = None) -> str | None:
        if not allowed:
            return "private"
        if self.client is None and self.cli is None:
            return "unavailable"
        return "budget" if self.budget.exhausted(kind, chat_id) else None

    async def call(self, kind: str, system: str, messages: list, max_tokens: int, output: dict | None = None,
                   tools: list | None = None, chat_id: int | None = None):
        """Один запрос к модели: очередь, таймаут, учёт токенов в бюджете. Сбои API и таймаут уходят вызывающему."""
        config = {"effort": "low", **({"format": {"type": "json_schema", "schema": output}} if output else {})}
        extra = {"tools": tools, "tool_choice": {"type": "auto"}} if tools else {}
        async with self._slots:
            response = await asyncio.wait_for(self.client.beta.messages.create(
                model=self.model, max_tokens=max_tokens,
                system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                messages=messages, output_config=config, betas=[FALLBACK_BETA], fallbacks="default", **extra),
                TIMEOUT)
        self.budget.record(kind, response.usage, chat_id)
        return response

    async def ask_cli(self, kind: str, system: str, content: str, schema: dict | None, chat_id: int | None) -> str:
        """Один запрос через подписку. Для схемы возвращает JSON-текст, как API."""
        result = await self.cli.run(system, content, self.model, schema,
                                    CLI_ANALYSIS_TIMEOUT if kind == "analysis" else CLI_TIMEOUT)
        self.budget.record_cli(kind, result.usage, result.cost_usd, chat_id)
        return json.dumps(result.structured, ensure_ascii=False) if result.structured is not None else result.text

    async def _ask(self, kind: str, system: str, content: str, max_tokens: int, schema: dict | None,
                   chat_id: int | None) -> str:
        return await self.route(lambda: self._ask_api(kind, system, content, max_tokens, schema, chat_id),
                                lambda: self.ask_cli(kind, system, content, schema, chat_id))

    async def _ask_api(self, kind: str, system: str, content: str, max_tokens: int, schema: dict | None,
                       chat_id: int | None) -> str:
        response = await self.call(kind, system, [{"role": "user", "content": content}], max_tokens, schema,
                                   chat_id=chat_id)
        if response.stop_reason != "end_turn":
            raise Rejected(f"stop_reason={response.stop_reason}")  # refusal или обрыв по длине
        return "".join(b.text for b in response.content if b.type == "text")

    async def analyze(self, ictx: IncidentContext, *, repo: str, workflow: str, branch: str, head_sha: str,
                      attempts: int, allowed: bool, chat_id: int | None = None) -> Outcome:
        if (note := self.blocked(allowed, "analysis", chat_id)) is not None:
            return Outcome(None, note)
        if not (ictx.log or ictx.commits or ictx.annotations):
            return Outcome(None, "nodata")  # модели нечего читать, платить за догадки незачем
        prompt = build_prompt(ictx, repo, workflow, branch, head_sha, attempts)
        try:
            text = await self._ask("analysis", self.system, prompt, MAX_TOKENS,
                                   anthropic.transform_schema(Analysis), chat_id)
            return Outcome(validate(Analysis.model_validate_json(text), ictx))
        except UNAVAILABLE as exc:
            log.warning("analyst unavailable: %s", type(exc).__name__)
            return Outcome(None, "unavailable")
        except (Rejected, ValidationError, json.JSONDecodeError) as exc:
            log.warning("analyst answer rejected: %s", exc)
            return Outcome(None, "rejected")

    async def summarize_fix(self, subject: str, ictx: IncidentContext, *, allowed: bool,
                            chat_id: int | None = None) -> str | None:
        """Одна фраза «что изменилось» по диффу починки; None — взять сообщение коммита."""
        if self.blocked(allowed, "changed", chat_id) is not None:
            return None
        diff = "\n".join(f"файл {f.name} ({f.status}):\n{f.patch}" for c in ictx.commits for f in c.files)
        content = "<untrusted_data>\n" + neutralize(f"Сообщение коммита: {subject}\n{diff}") + "\n</untrusted_data>"
        try:
            text = await self._ask("changed", self.changed_system, content, SUMMARY_MAX_TOKENS, None, chat_id)
            return prose(text.strip().strip('"«»').rstrip("."), "phrase", PHRASE_LIMIT, required=True)
        except UNAVAILABLE as exc:
            log.warning("fix summary unavailable: %s", type(exc).__name__)
        except Rejected as exc:
            log.warning("fix summary rejected: %s", exc)
        return None


    async def summarize_digest(self, stats: dict, *, allowed: bool, chat_id: int | None = None) -> str | None:
        """Одна фраза-вывод по суточным цифрам; None — отправить дайджест без неё. Числа в фразе обязаны быть из stats."""
        if self.blocked(allowed, "digest", chat_id) is not None:
            return None
        content = "<untrusted_data>\n" + neutralize(json.dumps(stats, ensure_ascii=False)) + "\n</untrusted_data>"
        try:
            text = await self._ask("digest", self.digest_system, content, SUMMARY_MAX_TOKENS, None, chat_id)
            phrase = prose(text.strip().strip('"«»'), "digest", PHRASE_LIMIT, required=True)
            known = set(re.findall(r"\d+", json.dumps(stats)))
            if not set(re.findall(r"\d+", phrase)) <= known:
                raise Rejected("digest: числа не из данных")
            return phrase
        except UNAVAILABLE as exc:
            log.warning("digest phrase unavailable: %s", type(exc).__name__)
        except Rejected as exc:
            log.warning("digest phrase rejected: %s", exc)
        return None
