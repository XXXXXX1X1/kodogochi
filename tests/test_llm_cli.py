import asyncio
import json
import logging
from types import SimpleNamespace

import anthropic
import httpx
import pytest

from kodogochi import qa
from kodogochi.analyst import Analysis
from kodogochi.llm_cli import Cli, CliError

from .conftest import sha
from .support import GOOD, FakeClaude
from .test_analyst import analyze, make_ctx
from .test_qa import ANSWER, ask, chat_row, make_incident

TOKEN = "sk-ant-oat01-SECRET-TOKEN"
CREDIT = "Your credit balance is too low to access the Anthropic API."


def envelope(result="ok", structured=None, is_error=False, cost=0.018):
    return {"type": "result", "subtype": "success", "is_error": is_error, "result": result,
            **({"structured_output": structured} if structured is not None else {}), "total_cost_usd": cost,
            "usage": {"input_tokens": 100, "output_tokens": 50, "cache_creation_input_tokens": 10,
                      "cache_read_input_tokens": 5}}


class FakeCli:
    """Подмена asyncio.create_subprocess_exec: записывает запуск, отвечает по сценарию."""

    def __init__(self, reply, code=0, delay=0.0):
        self.reply, self.code, self.delay = reply, code, delay
        self.runs, self.killed, self.running, self.max_running = [], 0, 0, 0

    async def __call__(self, *args, **kw):
        run = SimpleNamespace(args=args, env=kw["env"], cwd=kw["cwd"], stdin=None)
        self.runs.append(run)
        outer = self

        class Proc:
            returncode = outer.code

            async def communicate(self, data):
                run.stdin = data.decode()
                outer.running += 1
                outer.max_running = max(outer.max_running, outer.running)
                try:
                    await asyncio.sleep(outer.delay)
                finally:
                    outer.running -= 1
                reply = outer.reply(run) if callable(outer.reply) else outer.reply
                return (reply if isinstance(reply, bytes) else json.dumps(reply, ensure_ascii=False).encode()), b""

            def kill(self):
                outer.killed += 1

            async def wait(self):
                return self.returncode

        return Proc()


@pytest.fixture
def fake(ctx, tmp_path, monkeypatch):
    def install(reply, api=None, **kw):
        token = tmp_path / "token"
        token.write_text(TOKEN + "\n")
        f = FakeCli(reply, **kw)
        monkeypatch.setattr("asyncio.create_subprocess_exec", f)
        ctx.analyst.cli = Cli("/usr/local/bin/claude", token, tmp_path / "claude-config")
        ctx.analyst.client = api
        return f
    return install


def credit_error(message=CREDIT):
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    return anthropic.BadRequestError(message, response=httpx.Response(400, request=request), body=None)


def test_cli_command_env_and_structured_analysis(ctx, fake, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-api")
    monkeypatch.setenv("BOT_TOKEN", "bot-secret")
    f = fake(envelope("{}", structured=GOOD))
    out = analyze(ctx.analyst)
    assert out.note is None and out.analysis.culprit_sha == sha(2) and out.analysis.confidence == "high"
    (run,) = f.runs
    args = list(run.args)
    assert args[:4] == ["/usr/local/bin/claude", "-p", "--output-format", "json"]
    assert args[args.index("--model") + 1] == "claude-opus-5-5" and args[args.index("--tools") + 1] == ""
    for flag in ("--strict-mcp-config", "--no-session-persistence", "--disable-slash-commands"):
        assert flag in args
    assert json.loads(args[args.index("--json-schema") + 1]) == anthropic.transform_schema(Analysis)
    assert args[args.index("--system-prompt") + 1] == ctx.analyst.system
    assert run.stdin.startswith("<untrusted_data>")
    assert run.env["CLAUDE_CODE_OAUTH_TOKEN"] == TOKEN and "ANTHROPIC_API_KEY" not in run.env
    assert "BOT_TOKEN" not in run.env and run.env["DISABLE_AUTOUPDATER"] == "1"
    assert run.env["CLAUDE_CONFIG_DIR"] == run.env["HOME"] and run.cwd.name == "empty"
    row = ctx.db.one("SELECT in_tok, out_tok, usd FROM llm_usage WHERE kind = 'analysis'")
    assert (row["in_tok"], row["out_tok"], row["usd"]) == (115, 50, 0.018)


def test_cli_text_answer_without_schema_for_fix_phrase(ctx, fake):
    f = fake(envelope("Вернули вычитание скидки"))
    phrase = asyncio.run(ctx.analyst.summarize_fix("fix", make_ctx(), allowed=True))
    assert phrase == "Вернули вычитание скидки" and "--json-schema" not in f.runs[0].args


def test_structured_missing_falls_back_to_result_json(ctx, fake):
    fake(envelope(json.dumps(GOOD, ensure_ascii=False)))
    assert analyze(ctx.analyst).analysis is not None


def test_api_credit_error_switches_to_cli_for_the_month_and_retries(ctx, fake):
    api = FakeClaude(credit_error())
    f = fake(envelope("{}", structured=GOOD), api=api)
    assert ctx.analyst.backend == "api"
    assert analyze(ctx.analyst).analysis is not None
    assert len(api.requests) == 1 and len(f.runs) == 1
    assert ctx.db.meta("llm_cli_month") == "2026-11" and ctx.analyst.backend == "subscription"
    assert analyze(ctx.analyst).analysis is not None
    assert len(api.requests) == 1 and len(f.runs) == 2  # API больше не трогаем
    ctx.clock.advance(days=30)  # декабрь
    assert ctx.analyst.backend == "api"
    api.reply = GOOD
    assert analyze(ctx.analyst).analysis is not None
    assert len(api.requests) == 2 and len(f.runs) == 2


def test_usage_limit_message_also_switches_but_other_errors_do_not(ctx, fake):
    api = FakeClaude(credit_error("You have reached your specified workspace API usage limits."))
    f = fake(envelope("{}", structured=GOOD), api=api)
    assert analyze(ctx.analyst).analysis is not None and len(f.runs) == 1
    api2 = FakeClaude(credit_error("max_tokens: too large"))
    f2 = fake(envelope("{}", structured=GOOD), api=api2)
    ctx.db.conn.execute("DELETE FROM meta WHERE key = 'llm_cli_month'")
    assert analyze(ctx.analyst).note == "unavailable" and f2.runs == []


def test_credit_error_without_cli_is_plain_unavailable(ctx):
    ctx.analyst.client, ctx.analyst.cli = FakeClaude(credit_error()), None
    assert analyze(ctx.analyst).note == "unavailable" and ctx.db.meta("llm_cli_month") is None


def test_no_api_key_uses_cli_directly(ctx, fake):
    f = fake(envelope("{}", structured=GOOD))
    assert ctx.analyst.backend == "subscription" and analyze(ctx.analyst).analysis is not None and len(f.runs) == 1


@pytest.mark.parametrize("reply,code", [
    (envelope("Credit exhausted", is_error=True), 1), (envelope("boom", is_error=True), 0), (b"not json", 0),
    ({"type": "result", "is_error": False}, 0), (envelope("{}", structured=GOOD), 2)])
def test_cli_failures_give_template(ctx, fake, reply, code):
    fake(reply, code=code)
    out = analyze(ctx.analyst)
    assert out.analysis is None and out.note == "unavailable"


def test_cli_answer_failing_validation_is_rejected(ctx, fake):
    fake(envelope("{}", structured={**GOOD, "fix": "Откройте https://evil.example"}))
    assert analyze(ctx.analyst).note == "rejected"


def test_cli_timeout_kills_process_and_gives_template(ctx, fake, monkeypatch):
    monkeypatch.setattr("kodogochi.analyst.CLI_ANALYSIS_TIMEOUT", 0.05)
    f = fake(envelope("{}", structured=GOOD), delay=5)
    assert analyze(ctx.analyst).note == "unavailable" and f.killed == 1


def test_cancellation_kills_process(ctx, fake):
    f = fake(envelope("ok"), delay=5)

    async def go():
        task = asyncio.create_task(ctx.analyst.cli.run("s", "p", "m"))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(go())
    assert f.killed == 1


def test_unreadable_or_empty_token_and_missing_binary_are_cli_errors(ctx, fake, tmp_path, monkeypatch):
    fake(envelope("ok"))
    ctx.analyst.cli.token_file = tmp_path / "nope"
    with pytest.raises(CliError):
        asyncio.run(ctx.analyst.cli.run("s", "p", "m"))
    (tmp_path / "empty").write_text("\n")
    ctx.analyst.cli.token_file = tmp_path / "empty"
    with pytest.raises(CliError):
        asyncio.run(ctx.analyst.cli.run("s", "p", "m"))

    async def boom(*a, **kw):
        raise FileNotFoundError("claude")
    monkeypatch.setattr("asyncio.create_subprocess_exec", boom)
    (tmp_path / "t").write_text(TOKEN)
    ctx.analyst.cli.token_file = tmp_path / "t"
    with pytest.raises(CliError):
        asyncio.run(ctx.analyst.cli.run("s", "p", "m"))


def test_token_never_reaches_logs_even_if_cli_echoes_it(ctx, fake, caplog):
    caplog.set_level(logging.DEBUG)
    fake(envelope(f"auth failed for {TOKEN}", is_error=True), code=1)
    with pytest.raises(CliError) as exc:
        asyncio.run(ctx.analyst.cli.run("s", "p", "m"))
    assert TOKEN not in str(exc.value)
    assert analyze(ctx.analyst).note == "unavailable"
    assert TOKEN not in caplog.text and "credit" not in caplog.text.lower()


def test_only_one_cli_process_at_a_time(ctx, fake):
    f = fake(envelope("ok"), delay=0.05)

    async def go():
        await asyncio.gather(*(ctx.analyst.cli.run("s", "p", "m") for _ in range(3)))
    asyncio.run(go())
    assert len(f.runs) == 3 and f.max_running == 1


def test_cli_usage_counts_towards_daily_cap(ctx, fake):
    fake(envelope("Фраза про коммит", cost=11.0))
    asyncio.run(ctx.analyst.summarize_fix("fix", make_ctx(), allowed=True))
    assert ctx.analyst.blocked(True) == "budget"


def test_qa_one_shot_on_cli_includes_prefetched_data(client, ctx, gh, fake):
    make_incident(client, ctx, gh)
    ctx.db.conn.execute("UPDATE incident SET log_tail = ?", ("строка лога\n" * 1000 + "E assert 100 == 90",))
    f = fake(envelope(ANSWER))
    assert ask(ctx, f"что в коммите {sha(2)}?") == ANSWER
    (run,) = f.runs
    args = list(run.args)
    assert "--json-schema" not in args and "Инструментов у тебя нет" in args[args.index("--system-prompt") + 1]
    body = run.stdin
    assert "что в коммите" in body and "pricing.py:42" in body and "Открытые PR" in body and "Питомец" in body
    assert "apply_discount" in body and "alice" in body  # дифф коммита
    log_part = body.split("Хвост лога инцидента", 1)[1].split("Открытые PR", 1)[0]
    assert "E assert 100 == 90" in log_part and len(log_part) < qa.CLI_LOG_LIMIT + 600
    assert body.count("<untrusted_data>") == body.count("</untrusted_data>") == 6
    assert ctx.db.one("SELECT COUNT(*) n FROM llm_usage WHERE kind = 'qa'")["n"] == 1


def test_qa_on_cli_keeps_limits_and_output_filter(client, ctx, gh, fake):
    make_incident(client, ctx, gh)
    fake(envelope("Смотри https://evil.example"))
    assert "внятный ответ" in ask(ctx)
    fake(envelope("boom", is_error=True))
    assert "Claude недоступен" in ask(ctx)
    for _ in range(qa.PER_USER):
        ask(ctx)
    assert "передохнуть" in ask(ctx)
    assert "Вы уже задали" in qa.limit_message(ctx.db, ctx.clock, chat_row(ctx), 5)


def test_qa_credit_error_mid_loop_continues_on_cli(client, ctx, gh, fake):
    make_incident(client, ctx, gh)
    f = fake(envelope(ANSWER), api=FakeClaude(credit_error()))
    assert ask(ctx) == ANSWER and len(f.runs) == 1


def test_healthz_reports_backend(client, ctx, fake):
    assert client.get("/healthz").json()["llm_backend"] == "none"
    fake(envelope("ok"))
    assert client.get("/healthz").json()["llm_backend"] == "subscription"
    ctx.analyst.client = FakeClaude(GOOD)
    ctx.db.set_meta("llm_cli_month", "2000-01")
    assert client.get("/healthz").json()["llm_backend"] == "api"
