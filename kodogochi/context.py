"""Контекст упавшей сборки: job и шаг, лог шага, аннотации, коммиты с диффами.

Всё, что уходит дальше (в базу, Telegram, Claude), проходит редакцию секретов. Ошибки GitHub на отдельных
запросах не рвут сбор: недостающее помечается в notes, разбор строится по тому, что есть.
"""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field

import httpx

from .github import GitHub, GitHubError

log = logging.getLogger("kodogochi.context")

LOG_CHARS = 12_000
LOG_TAIL_LINES = 150
LOG_HEAD_PICKS = 40
MAX_COMMITS = 8
PATCH_FILE_CHARS = 3_000
PATCH_TOTAL_CHARS = 15_000
MAX_ANNOTATIONS = 10
FAILED = {"failure", "timed_out"}
LOG_GONE = {403, 404, 410}  # логи истекли или нет доступа: разбираем по аннотациям и коммитам

TIMESTAMP = re.compile(r"^﻿?\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z ?")
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
IMPORTANT = re.compile(r"error|fail|traceback|assert|exception|panic|fatal", re.I)
NOISE_FILES = re.compile(r"(\.lock|-lock\.json|\.min\.js|\.map|\.svg|\.snap)$")
PROCESS_EXIT = re.compile(r"^Process completed with exit code \d+\.?$")

SECRETS = [
    # Ключ без закрывающей строки (лог обрезан) маскируем до конца текста.
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S), "[скрыто]"),
    (re.compile(r"(?m)(?:^[A-Za-z0-9+/=]{20,}\n)+(?=-----END [A-Z ]*PRIVATE KEY-----)"), "[скрыто]\n"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"), "[скрыто]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), "[скрыто]"),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{10,}"), "[скрыто]"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"), "[скрыто]"),
    (re.compile(r"\b(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{16,}"), "[скрыто]"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"), "[скрыто]"),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{35}"), "[скрыто]"),
    (re.compile(r"\bnpm_[A-Za-z0-9]{36}"), "[скрыто]"),
    (re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"), "[скрыто]"),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{5,}"), "[скрыто]"),
    (re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=\-]{12,}", re.I), "Bearer [скрыто]"),
    # «token значение» и «Basic значение» в заголовках; нужна цифра, чтобы не трогать обычные слова
    (re.compile(r"(?i)\b(token|Basic)\s+(?=[\w.~+/=\-]*\d)[\w.~+/=\-]{12,}"), r"\1 [скрыто]"),
    (re.compile(r"(?<=//)[^/\s:@]+:[^@\s/]+@"), "[скрыто]@"),
    # Ключ может стоять в кавычках (JSON, словарь), значение тоже.
    (re.compile(r"(?i)([\"']?[\w.\-]{0,40}(?:password|passwd|secret|token|api[_-]?key|authorization)[\w.\-]{0,40}"
                r"[\"']?\s*[=:]\s*)(?!Bearer\s)(\"[^\"\n]*\"|'[^'\n]*'|(?:(?:Basic|token)\s+)?[^\s\"',}]+)"),
     r"\1[скрыто]"),
]

ERROR_LINE_RULES = [
    re.compile(r"^E\s+\S"),                                   # pytest: строка исключения
    re.compile(r"^FAILED\s"),                                 # pytest: итоговая строка
    re.compile(r"^[\w.]*(?:Error|Exception)\b"),               # python: строка исключения
    re.compile(r"^[\w./\\-]+:\d+:\d+:\s+[A-Z]+\d+"),          # линтеры: path:line:col: CODE
    re.compile(r"^##\[error\](?!Process completed)"),
    re.compile(r"error|exception|failed|fatal|traceback", re.I),
]
LOCATION = re.compile(r"(?<![\w/.\-])((?:[\w.\-]+/)*[\w.\-]+\.(?:py|js|ts|tsx|jsx|go|rs|java|kt|rb|php|cs|cpp|cc|c|h|ya?ml|toml|json))"
                      r"[:(](\d+)")
LIB_PATH = re.compile(r"site-packages|node_modules|/usr/lib|/opt/hostedtoolcache|\.venv")


def redact(text: str) -> str:
    for pattern, repl in SECRETS:
        text = pattern.sub(repl, text)
    return text


def clean_lines(raw: str) -> list[str]:
    return [TIMESTAMP.sub("", ANSI.sub("", line)).rstrip("\r") for line in raw.splitlines()]


def failed_block(lines: list[str]) -> list[str]:
    """Блок упавшего шага: от ближайшего ##[group] перед первой ##[error] до самой ошибки включительно.

    После ##[error] идут уже чужие шаги и «Post job cleanup» — для разбора это шум."""
    err = next((i for i, line in enumerate(lines) if line.startswith("##[error]")), None)
    if err is None:
        return lines
    starts = [i for i, line in enumerate(lines) if line.startswith("##[group]")]
    begin = max((i for i in starts if i <= err), default=0)
    return lines[begin:err + 1]


def trim_block(block: list[str]) -> str:
    """Хвост блока и важные строки из начала, не больше LOG_CHARS (при обрезке остаётся конец)."""
    if len(block) > LOG_TAIL_LINES:
        head = block[:-LOG_TAIL_LINES]
        picked = [line for line in head[1:] if IMPORTANT.search(line)][:LOG_HEAD_PICKS]
        skipped = len(head) - 1 - len(picked)
        block = head[:1] + picked + [f"[... пропущено строк: {skipped} ...]"] + block[-LOG_TAIL_LINES:]
    text = "\n".join(block).strip("\n")
    if len(text) > LOG_CHARS:
        text = text[-LOG_CHARS:]
        text = "[... начало обрезано ...]\n" + text[text.find("\n") + 1:]
    return text


def prepare_log(raw: str) -> str:
    """Секреты маскируем до обрезки: иначе строка BEGIN PRIVATE KEY может отпасть, а тело ключа остаться."""
    return trim_block(redact("\n".join(failed_block(clean_lines(raw)))).split("\n"))


def first_error(log: str) -> str:
    """Самая информативная строка лога: исключение теста, итог pytest, замечание линтера, иначе последняя."""
    lines = [line.strip() for line in log.splitlines() if line.strip()]
    lines = [line for line in lines if not line.startswith("##[error]") or not PROCESS_EXIT.match(line[9:])]
    for rule in ERROR_LINE_RULES:
        for line in lines:
            if rule.search(line):
                return re.sub(r"^(?:E\s+|##\[error\])", "", line)[:200]
    visible = [line for line in lines if not line.startswith(("##[", "[..."))]
    return visible[-1][:200] if visible else ""


def find_location(log: str, line_hint: str = "") -> str | None:
    for source in (line_hint, log):
        for m in LOCATION.finditer(source):
            if not LIB_PATH.search(m.group(1)):
                return f"{m.group(1)}:{m.group(2)}"
    return None


@dataclass
class FileDiff:
    name: str
    status: str
    patch: str


@dataclass
class Commit:
    sha: str
    author: str
    subject: str
    url: str
    files: list[FileDiff] = field(default_factory=list)

    @property
    def short(self) -> str:
        return self.sha[:7]


@dataclass
class IncidentContext:
    job_id: int | None = None
    job_name: str | None = None
    failed_step: str | None = None
    log: str = ""
    log_available: bool = False
    annotations: list[dict] = field(default_factory=list)
    base_sha: str | None = None
    commits: list[Commit] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def error_line(self) -> str:
        return first_error(self.log)

    @property
    def location(self) -> str | None:
        if self.annotations:
            a = self.annotations[0]
            return f"{a['path']}:{a['line']}"
        return find_location(self.log, self.error_line)


def commit_from(raw: dict) -> Commit:
    info = raw["commit"]
    login = (raw.get("author") or {}).get("login")
    subject = (info.get("message") or "").splitlines()[0][:100] if info.get("message") else ""
    return Commit(sha=raw["sha"], author=login or info["author"]["name"], subject=redact(subject),
                  url=raw.get("html_url", ""), files=_files(raw.get("files") or []))


def _files(raw: list[dict]) -> list[FileDiff]:
    return [FileDiff(f["filename"], f.get("status", "modified"), f["patch"]) for f in raw
            if f.get("patch") and not NOISE_FILES.search(f["filename"])]


def fit_patches(commits: list[Commit]) -> None:
    """Дифф каждого файла ≤3k, всего ≤15k; бюджет сначала достаётся свежим коммитам."""
    remaining = PATCH_TOTAL_CHARS
    for commit in reversed(commits):
        for f in commit.files:
            patch = redact(f.patch)
            cut = min(PATCH_FILE_CHARS, remaining)
            if len(patch) > cut:
                patch = patch[:max(cut, 0)] + "\n[... дифф обрезан ...]" if cut > 0 else ""
            f.patch = patch
            remaining -= len(patch)
        commit.files = [f for f in commit.files if f.patch]


async def _safe(coro, what: str, notes: list[str]):
    try:
        return await coro
    except (GitHubError, httpx.HTTPError) as exc:
        status = getattr(exc, "status", None) or type(exc).__name__
        log.warning("context: %s failed (%s)", what, status)
        notes.append(f"{what}: {status}")
        return None


async def last_green_sha(api: GitHub, token: str, owner: str, name: str, workflow_id: int, branch: str) -> str | None:
    data = await api.get(f"/repos/{owner}/{name}/actions/workflows/{workflow_id}/runs", token,
                         {"branch": branch, "status": "success", "per_page": 1})
    runs = data.get("workflow_runs") or []
    return runs[0]["head_sha"] if runs else None


async def failed_job(api: GitHub, token: str, owner: str, name: str, run_id: int) -> tuple[dict | None, dict | None]:
    data = await api.get(f"/repos/{owner}/{name}/actions/runs/{run_id}/jobs", token, {"per_page": 100})
    jobs = data.get("jobs") or []
    job = (next((j for j in jobs if j.get("conclusion") in FAILED), None)
           or next((j for j in jobs if j.get("conclusion") not in (None, "success", "skipped")), None))
    if job is None:
        return None, None
    step = next((s for s in job.get("steps") or [] if s.get("conclusion") in FAILED), None)
    return job, step


async def load_log(api: GitHub, token: str, owner: str, name: str, job_id: int) -> str | None:
    """None: GitHub не отдал лог (истёк срок или нет доступа)."""
    try:
        return await api.download(f"/repos/{owner}/{name}/actions/jobs/{job_id}/logs", token)
    except GitHubError as exc:
        if exc.status in LOG_GONE:
            return None
        raise


async def load_annotations(api: GitHub, token: str, owner: str, name: str, job_id: int) -> list[dict]:
    raw = await api.get(f"/repos/{owner}/{name}/check-runs/{job_id}/annotations", token, {"per_page": 50})
    found = []
    for a in raw or []:
        message = (a.get("message") or "").strip()
        if a.get("annotation_level") != "failure" or not a.get("path") or PROCESS_EXIT.match(message):
            continue
        found.append({"path": a["path"], "line": a.get("start_line") or 0, "message": redact(message)[:300]})
    return found[:MAX_ANNOTATIONS]


async def load_commits(api: GitHub, token: str, owner: str, name: str, base: str | None, head: str,
                       notes: list[str]) -> list[Commit]:
    base_url = f"/repos/{owner}/{name}"
    if base and base != head:
        cmp = await api.get(f"{base_url}/compare/{base}...{head}", token)
        raw = cmp["commits"][-MAX_COMMITS:]
        if len(cmp["commits"]) == 1:  # единственный коммит: его файлы уже в сравнении
            return [commit_from({**raw[0], "files": cmp.get("files")})]
        found = await asyncio.gather(*(_safe(api.get(f"{base_url}/commits/{c['sha']}", token),
                                             f"commit {c['sha'][:7]}", notes) for c in raw))
        return [commit_from(full) if full else commit_from(c) for c, full in zip(raw, found)]
    return [commit_from(await api.get(f"{base_url}/commits/{head}", token))]


async def collect(api: GitHub, token: str, owner: str, name: str, *, run_id: int, head_sha: str,
                  workflow_id: int, branch: str, base_sha: str | None) -> IncidentContext:
    ctx = IncidentContext()
    job_step = await _safe(failed_job(api, token, owner, name, run_id), "jobs", ctx.notes)
    if job_step and job_step[0]:
        job, step = job_step
        ctx.job_id, ctx.job_name = job["id"], job.get("name")
        ctx.failed_step = step.get("name") if step else None
    if base_sha is None:
        base_sha = await _safe(last_green_sha(api, token, owner, name, workflow_id, branch), "last green", ctx.notes)
    ctx.base_sha = base_sha

    async def logs():
        raw = await load_log(api, token, owner, name, ctx.job_id)
        if raw is not None:
            ctx.log, ctx.log_available = prepare_log(raw), True
        else:
            ctx.notes.append("log: недоступен")

    tasks = [_safe(load_commits(api, token, owner, name, base_sha, head_sha, ctx.notes), "commits", ctx.notes)]
    if ctx.job_id is not None:
        tasks += [_safe(logs(), "log", ctx.notes),
                  _safe(load_annotations(api, token, owner, name, ctx.job_id), "annotations", ctx.notes)]
    results = await asyncio.gather(*tasks)
    ctx.commits = results[0] or []
    if len(results) > 2:
        ctx.annotations = results[2] or []
    fit_patches(ctx.commits)
    return ctx
