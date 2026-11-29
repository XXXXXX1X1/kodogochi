"""Заготовки для тестов инцидентов: данные GitHub, лог pytest, подменный Claude."""
import asyncio
import json
from types import SimpleNamespace

import anthropic

from .conftest import sha

LOG_ERROR = "E       assert 100 == 90"


def commit_json(n, login="alice", subject="refactor: вынес расчёт цены", name="Alice A", files=None):
    return {"sha": sha(n), "html_url": f"https://github.com/team/project/commit/{sha(n)}",
            "commit": {"message": subject + "\n\nподробности", "author": {"name": name}},
            "author": {"login": login} if login else None,
            "files": files if files is not None else [
                {"filename": "pricing.py", "status": "modified",
                 "patch": "@@ -40,3 +40,3 @@\n def apply_discount(price, discount):\n-    return price - discount\n+    return price"}]}


def pytest_log(error=LOG_ERROR, secret=None):
    lines = ["2026-11-23T03:00:00.0000000Z ##[group]Run actions/checkout@v4", "2026-11-23T03:00:01.0000000Z checkout ok",
             "2026-11-23T03:00:02.0000000Z ##[endgroup]", "2026-11-23T03:00:03.0000000Z ##[group]Run pytest",
             "2026-11-23T03:00:04.0000000Z pytest", "2026-11-23T03:00:05.0000000Z ##[endgroup]",
             "2026-11-23T03:00:06.0000000Z \x1b[31mFAILED\x1b[0m tests/test_pricing.py::test_total_with_discount",
             "2026-11-23T03:00:07.0000000Z tests/test_pricing.py:18: AssertionError",
             f"2026-11-23T03:00:08.0000000Z {error}"]
    if secret:
        lines.append(f"2026-11-23T03:00:08.5000000Z token={secret}")
    lines += ["2026-11-23T03:00:09.0000000Z ##[error]Process completed with exit code 1.",
              "2026-11-23T03:00:10.0000000Z ##[group]Post job cleanup.", "2026-11-23T03:00:11.0000000Z cleanup"]
    return "\n".join(lines)


def register_failure(gh, run_number, *, attempt=1, job_id=9000, log=None, annotations=None, head=None,
                     base=None, commits=(), step="Run tests"):
    """Подготовить GitHub к падению запуска run_number: job, лог, аннотации и сравнение коммитов."""
    run_id = run_number * 100 + attempt
    gh.jobs[run_id] = [{"id": job_id, "name": "test", "conclusion": "failure",
                        "steps": [{"name": "Set up job", "conclusion": "success"},
                                  {"name": step, "conclusion": "failure"}]}]
    gh.logs[job_id] = log if log is not None else pytest_log()
    gh.annotations[job_id] = annotations or []
    head = head or sha(run_number)
    for c in commits:
        gh.commits[c["sha"]] = c
    if base:
        gh.compares[f"{base}...{head}"] = {"commits": [{k: v for k, v in c.items() if k != "files"} for c in commits],
                                           "files": commits[0]["files"] if len(commits) == 1 else []}


GOOD = {"category": "test", "headline": "Тест test_total_with_discount получает 100 вместо 90",
        "what_broke": "Шаг Run tests упал: ожидали 90, а посчитано 100, скидка не применяется.",
        "where": "pricing.py:42", "why": "apply_discount теперь возвращает price вместо price - discount.",
        "culprit_sha": sha(2)[:7], "culprit_reason": "Коммит потерял вычитание скидки.",
        "evidence": LOG_ERROR, "fix": "Вернуть вычитание в apply_discount: return price - discount.",
        "verify": "pytest tests/test_pricing.py", "confidence": "high", "flaky_suspected": False}


def usage(inp=1000, out=500):
    return SimpleNamespace(input_tokens=inp, output_tokens=out, cache_creation_input_tokens=0,
                           cache_read_input_tokens=0)


class FakeClaude:
    """beta.messages.create: поведение задаётся ответом, списком ответов или ошибкой."""

    def __init__(self, reply=None, stop="end_turn"):
        self.reply, self.stop, self.requests = reply, stop, []
        self.beta = SimpleNamespace(messages=self)

    async def create(self, **kw):
        self.requests.append(kw)
        reply = self.reply(kw) if callable(self.reply) else self.reply
        if isinstance(reply, Exception):
            raise reply
        if reply == "slow":
            await asyncio.sleep(60)
        text = reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False)
        return SimpleNamespace(stop_reason=self.stop, content=[SimpleNamespace(type="text", text=text)],
                               usage=usage())


def api_error():
    return anthropic.APIConnectionError(request=None)


PHRASE = "Вернули вычитание скидки в apply_discount"


def claude_script(analysis=GOOD, phrase=PHRASE):
    """Разбор по запросу со схемой, одна фраза по запросу без схемы."""
    return lambda kw: analysis if "format" in kw["output_config"] else phrase
