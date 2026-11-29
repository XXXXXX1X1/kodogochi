"""Запасной путь к модели: Claude Code CLI (`claude -p`) по подписке владельца.

Токен читается из файла при каждом вызове и нигде не логируется. Процесс один за раз: ему нужно около 200 МБ памяти.
"""
from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass
from pathlib import Path


class CliError(Exception):
    """CLI не дал ответа: не запустился, упал, вернул ошибку или невалидный JSON."""


@dataclass
class CliResult:
    text: str
    structured: dict | None
    usage: dict  # input (с кэшем) и output, токенов
    cost_usd: float


class Cli:
    def __init__(self, binary: str, token_file: Path, state_dir: Path):
        self.binary, self.token_file, self.state_dir = binary, token_file, state_dir
        self._one_at_a_time = asyncio.Semaphore(1)

    def _token(self) -> str:
        try:
            token = self.token_file.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise CliError(f"файл токена не читается: {type(exc).__name__}") from exc
        if not token:
            raise CliError("файл токена пуст")
        return token

    def _env(self, token: str) -> dict:
        # Ключ API не передаём: иначе CLI уйдёт на него, а не на подписку. Остальные секреты сервиса ребёнку не нужны.
        return {"PATH": os.environ.get("PATH", ""), "CLAUDE_CODE_OAUTH_TOKEN": token,
                "CLAUDE_CONFIG_DIR": str(self.state_dir), "HOME": str(self.state_dir), "DISABLE_AUTOUPDATER": "1"}

    async def run(self, system: str, prompt: str, model: str, schema: dict | None = None,
                  timeout: float = 60.0) -> CliResult:
        token = self._token()
        empty = self.state_dir / "empty"
        try:
            empty.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise CliError(f"рабочий каталог недоступен: {type(exc).__name__}") from exc
        args = [self.binary, "-p", "--output-format", "json", "--model", model, "--tools", "",
                "--strict-mcp-config", "--no-session-persistence", "--disable-slash-commands",
                "--system-prompt", system, *(["--json-schema", json.dumps(schema)] if schema else [])]
        async with self._one_at_a_time:
            try:
                proc = await asyncio.create_subprocess_exec(
                    *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE, env=self._env(token), cwd=empty)
            except OSError as exc:
                raise CliError(f"CLI не запустился: {type(exc).__name__}") from exc
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(prompt.encode()), timeout)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                proc.kill()
                await proc.wait()
                raise
        return _parse(proc.returncode, stdout, stderr, token)


def _scrub(text: str, token: str) -> str:
    return text.replace(token, "***")[:200]


def _parse(code: int | None, stdout: bytes, stderr: bytes, token: str) -> CliResult:
    try:
        data = json.loads(stdout.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        data = None
    if not isinstance(data, dict):
        raise CliError(f"exit {code}, ответ не JSON: " + _scrub(stderr.decode("utf-8", "replace"), token))
    if code != 0 or data.get("is_error"):
        raise CliError(f"exit {code}: " + _scrub(str(data.get("result", "")), token))
    result = data.get("result")
    if not isinstance(result, str):
        raise CliError("в ответе нет поля result")
    usage = data.get("usage") or {}
    tokens_in = sum(int(usage.get(k) or 0) for k in
                    ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    structured = data.get("structured_output")
    return CliResult(result, structured if isinstance(structured, dict) else None,
                     {"input": tokens_in, "output": int(usage.get("output_tokens") or 0)},
                     float(data.get("total_cost_usd") or 0.0))
