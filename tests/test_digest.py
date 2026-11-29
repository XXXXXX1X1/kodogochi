import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest

from kodogochi import app as app_module
from kodogochi import bot as B
from kodogochi import digest
from kodogochi.clock import iso

from .conftest import CHAT, START
from .support import FakeClaude, api_error

_wf = [1000]


def incident(ctx, *, opened_ago_h, minutes=None, step="Run tests", fixer="bob", rerun=0, chat=CHAT, repo=42):
    """Строка инцидента: закрытая, если указан простой в минутах, иначе открытая."""
    _wf[0] += 1
    opened = ctx.clock.now() - timedelta(hours=opened_ago_h)
    resolved = opened + timedelta(minutes=minutes) if minutes is not None else None
    with ctx.db.tx() as c:
        c.execute(
            "INSERT INTO incident (chat_id, repo_id, workflow_id, workflow_name, branch, status, opened_at,"
            " resolved_at, run_id, run_number, run_attempt, head_sha, failed_step, fix_sha, fix_author, fix_rerun)"
            " VALUES (?, ?, ?, 'CI', 'main', ?, ?, ?, 1, 1, 1, ?, ?, ?, ?, ?)",
            (chat, repo, _wf[0], "resolved" if resolved else "open", iso(opened), iso(resolved), "a" * 40, step,
             "b" * 40 if resolved else None, fixer if resolved else None, rerun))


def fill(ctx):
    incident(ctx, opened_ago_h=5, minutes=30)
    incident(ctx, opened_ago_h=4, minutes=90, step="Lint", fixer="alice")
    incident(ctx, opened_ago_h=3, minutes=10, rerun=1)
    incident(ctx, opened_ago_h=2)
    incident(ctx, opened_ago_h=30, minutes=60)  # вчерашний: в сутки не входит


def stats(ctx):
    return digest.collect(ctx.db, CHAT, ctx.clock.now())


def test_stats_are_counted_over_the_last_24_hours(ctx):
    fill(ctx)
    s = stats(ctx)
    assert (s["failures"], s["fixed"], s["reruns"], s["open_now"]) == (4, 3, 1, 1)
    assert (s["avg_minutes"], s["max_minutes"]) == (43, 90)
    assert s["top_steps"][0] == {"step": "Run tests", "times": 3}
    assert s["fixers"] == [{"name": "alice", "times": 1}, {"name": "bob", "times": 1}]  # перезапуск не засчитан


def test_text_has_all_facts_and_is_escaped(ctx):
    fill(ctx)
    incident(ctx, opened_ago_h=1, step="<b>x</b>")
    text = digest.text("Бублик", stats(ctx), "Чаще всего падали тесты")
    assert "Упало: 5, починено 3 (перезапуском 1)" in text
    assert "в среднем 43 мин, дольше всего 1 ч 30 мин" in text and "«Run tests» (3)" in text
    assert "Чинили: alice (1), bob (1)" in text and "Красных сборок сейчас: 2" in text and "Чаще всего падали" in text
    assert "<b>x</b>" not in text and "&lt;b&gt;x" in text


@pytest.mark.parametrize("make,avatar", [(lambda ctx: None, "happy"), (lambda ctx: incident(ctx, opened_ago_h=1, minutes=5), "proud"),
                                        (lambda ctx: incident(ctx, opened_ago_h=1), "worried")])
def test_avatar_follows_the_day(ctx, make, avatar):
    make(ctx)
    assert digest.avatar_for(stats(ctx)) == avatar


def test_quiet_day_text(ctx):
    assert "Сборки не падали и не чинились" in digest.text("Бублик", stats(ctx), None)
    assert "Сейчас всё зелёное" in digest.text("Бублик", stats(ctx), None)


def run_due(ctx):
    asyncio.run(digest.send_due(ctx))


def to_nine(ctx, extra_minutes=0):
    ctx.clock.advance(days=1, hours=-1, minutes=extra_minutes)  # вторник 09:00 по Новосибирску


def test_scheduled_digest_goes_once_a_day_inside_the_morning_window(ctx):
    fill(ctx)
    ctx.analyst.client = FakeClaude("Чаще всего падал Run tests, чинили быстро")
    run_due(ctx)
    run_due(ctx)
    (msg,) = ctx.bot.posted.values()
    assert msg["avatar"] == "worried" and "итоги за сутки" in msg["caption"]
    assert ctx.db.one("SELECT digest_date FROM chat")["digest_date"] == "2026-11-23"
    to_nine(ctx)
    incident(ctx, opened_ago_h=1, minutes=20)
    run_due(ctx)
    assert len(ctx.bot.posted) == 2 and ctx.db.one("SELECT digest_date FROM chat")["digest_date"] == "2026-11-24"


def test_digest_skips_quiet_days_and_late_hours(ctx):
    to_nine(ctx)
    run_due(ctx)  # событий нет
    assert ctx.bot.posted == {} and ctx.db.one("SELECT digest_date FROM chat")["digest_date"] == "2026-11-24"
    fill(ctx)
    with ctx.db.tx() as c:
        c.execute("UPDATE chat SET digest_date = NULL")
    ctx.clock.advance(hours=5)  # 14:00: окно утренней сводки закрыто
    run_due(ctx)
    assert ctx.bot.posted == {} and ctx.db.one("SELECT digest_date FROM chat")["digest_date"] is None


def test_phrase_from_claude_is_added_only_with_numbers_from_data(ctx):
    fill(ctx)
    chat = ctx.db.one("SELECT * FROM chat")
    ctx.analyst.client = FakeClaude("За сутки было 4 падения, быстро починили")
    asyncio.run(digest.send_digest(ctx, chat))
    assert "За сутки было 4 падения" in list(ctx.bot.posted.values())[-1]["caption"]
    ctx.analyst.client = FakeClaude("За сутки было 99 падений")
    asyncio.run(digest.send_digest(ctx, chat))
    assert "99" not in list(ctx.bot.posted.values())[-1]["caption"]
    request = ctx.analyst.client.requests[0]
    assert "<untrusted_data>" in request["messages"][0]["content"] and request["output_config"] == {"effort": "low"}


def test_digest_without_claude_budget_or_deep_mode_has_no_phrase_and_no_call(ctx):
    fill(ctx)
    claude = FakeClaude("Хороший день без лишних падений")
    ctx.analyst.client = claude
    ctx.budget.daily_usd = 0
    asyncio.run(digest.send_digest(ctx, ctx.db.one("SELECT * FROM chat")))
    ctx.budget.daily_usd = 5
    with ctx.db.tx() as c:
        c.execute("UPDATE chat SET llm_mode = 'template'")
    asyncio.run(digest.send_digest(ctx, ctx.db.one("SELECT * FROM chat")))
    ctx.analyst.client = FakeClaude(api_error())
    asyncio.run(digest.send_digest(ctx, ctx.db.one("SELECT * FROM chat")))
    assert claude.requests == [] and all("итоги за сутки" in m["caption"] for m in ctx.bot.posted.values())
    assert len(ctx.bot.posted) == 3


def test_digest_tokens_are_accounted_in_budget(ctx):
    fill(ctx)
    ctx.analyst.client = FakeClaude("Было 4 падения")
    asyncio.run(digest.send_digest(ctx, ctx.db.one("SELECT * FROM chat")))
    assert ctx.db.one("SELECT in_tok, out_tok FROM llm_usage WHERE kind = 'digest'")["out_tok"] == 500


def test_forbidden_pauses_chat(ctx):
    from aiogram.exceptions import TelegramForbiddenError
    from aiogram.methods import SendMessage
    fill(ctx)
    ctx.bot.fail["send_message"] = TelegramForbiddenError(SendMessage(chat_id=1, text="x"), "kicked")
    ctx.avatars.directory = ctx.avatars.directory / "missing"  # без картинок бот пишет текстом
    assert asyncio.run(digest.send_digest(ctx, ctx.db.one("SELECT * FROM chat"))) is False
    assert ctx.db.one("SELECT delivery_blocked FROM chat")["delivery_blocked"] == 1


class Msg:
    def __init__(self, ctx, user_id=7):
        self.chat = SimpleNamespace(id=CHAT)
        self.from_user = SimpleNamespace(id=user_id, first_name="Аня")
        self.bot = ctx.bot
        self.replies = []

    async def reply(self, text, **kw):
        self.replies.append(text)

    answer = reply


def test_digest_command_is_admin_only(ctx):
    fill(ctx)
    msg = Msg(ctx, user_id=5)
    asyncio.run(B.group_digest(msg, ctx))
    assert "администратор" in msg.replies[0] and ctx.bot.posted == {}


def test_digest_command_cooldown_survives_restart_and_has_five_minutes(ctx):
    fill(ctx)
    msg = Msg(ctx)
    asyncio.run(B.group_digest(msg, ctx))
    ctx.clock.advance(minutes=4)
    asyncio.run(B.group_digest(msg, ctx))  # перезапуск процесса: память пуста, пауза лежит в базе
    assert len(ctx.bot.posted) == 1 and "Подождите" in msg.replies[0]


def test_one_chat_cannot_spend_more_than_its_share_of_daily_budget(ctx):
    usage = type("U", (), {"input_tokens": 0, "output_tokens": 100_000})()  # 2 доллара
    ctx.budget.record("analysis", usage, CHAT)
    assert ctx.budget.exhausted("analysis", CHAT)       # 20% от 5 долларов = 1 доллар
    assert not ctx.budget.exhausted("analysis", -999)   # другой чат не затронут
    assert not ctx.budget.exhausted("analysis")


def test_questions_and_digests_cannot_drain_pool_reserved_for_incident_analysis(ctx):
    usage = type("U", (), {"input_tokens": 0, "output_tokens": 210_000})()  # 4.2 доллара: больше 40% от 10
    ctx.budget.record("qa", usage)
    assert ctx.budget.exhausted("qa") and ctx.budget.exhausted("digest")
    assert not ctx.budget.exhausted("analysis") and not ctx.budget.exhausted("changed")


def test_digest_command_has_cooldown(ctx):
    fill(ctx)
    msg = Msg(ctx)
    asyncio.run(B.group_digest(msg, ctx))
    assert len(ctx.bot.posted) == 1 and msg.replies == []
    asyncio.run(B.group_digest(msg, ctx))
    assert len(ctx.bot.posted) == 1 and "Подождите" in msg.replies[0]
    ctx.clock.advance(minutes=6)
    asyncio.run(B.group_digest(msg, ctx))
    assert len(ctx.bot.posted) == 2


def test_digest_command_needs_connected_chat(ctx):
    with ctx.db.tx() as c:
        c.execute("UPDATE chat SET status = 'disabled'")
    msg = Msg(ctx)
    asyncio.run(B.group_digest(msg, ctx))
    assert "/connect" in msg.replies[0] and ctx.bot.posted == {}


# ---------- меню и /help ----------

def test_help_lists_every_menu_command_and_menu_has_three_scopes(ctx):
    msg = Msg(ctx)
    asyncio.run(B.show_help(msg))
    for command in app_module.ADMIN_COMMANDS:
        assert f"/{command.command}" in msg.replies[0]
    asyncio.run(app_module.set_menu(ctx.bot))
    assert [scope for _, scope in ctx.bot.menus] == ["BotCommandScopeAllGroupChats",
                                                     "BotCommandScopeAllChatAdministrators",
                                                     "BotCommandScopeAllPrivateChats"]
    members, admins = ctx.bot.menus[0][0], ctx.bot.menus[1][0]
    assert {"pet", "ask", "help"} <= set(members) and not {"connect", "digest"} & set(members)
    assert {"break", "fix"} <= set(members)
    assert set(members) < set(admins) and {"connect", "digest", "deep", "name", "tz", "disable"} <= set(admins)


def test_help_text_is_valid_telegram_html():
    assert B.HELP.count("<b>") == B.HELP.count("</b>") and "<" not in B.HELP.replace("<b>", "").replace("</b>", "")


# ---------- карточка /pet ----------

def test_pet_card_lists_waiting_prs_with_age_and_fits_caption(ctx):
    with ctx.db.tx() as c:
        for n in range(1, 6):
            c.execute("INSERT INTO pull_request (repo_id, number, chat_id, author_login, title, opened_at, updated_at,"
                      " state, eligible_since) VALUES (42, ?, ?, 'alice', ?, ?, ?, 'open', ?)",
                      (n, CHAT, "очень длинное название " * 5, iso(START), iso(START), iso(START - timedelta(hours=n))))
    ctx.clock.advance(hours=1)
    text, markup, avatar = B.pet_card(ctx, CHAT)
    assert "PR без ревью: 5" in text and "• #5 «очень длинное название очень длинное...» (alice), ждёт 6 ч" in text
    assert text.index("• #5") < text.index("• #4") < text.index("• #3") and text.count("• #") == 3 and len(text) <= 1024 and avatar == "happy"


def test_pet_card_caption_never_exceeds_limit_with_many_repos_and_incidents(ctx):
    for i in range(8):
        make_chat_repo(ctx, 100 + i)
        incident(ctx, opened_ago_h=1, repo=100 + i)
    with ctx.db.tx() as c:
        c.execute("UPDATE incident SET analysis = ?", ('{"headline": "' + "я" * 80 + '"}',))
        for n in range(1, 4):
            c.execute("INSERT INTO pull_request (repo_id, number, chat_id, author_login, title, opened_at, updated_at,"
                      " state, eligible_since) VALUES (42, ?, ?, 'a' , ?, ?, ?, 'open', ?)",
                      (n, CHAT, "я" * 100, iso(START), iso(START), iso(START)))
    text = B.pet_card(ctx, CHAT)[0]
    assert len(text) <= 1024 and "Открытые инциденты: 8" in text and "и ещё 4" in text


def make_chat_repo(ctx, repo_id):
    with ctx.db.tx() as c:
        c.execute("INSERT INTO repo (github_repo_id, chat_id, installation_id, owner, name, private, default_branch,"
                  " connected_at) VALUES (?, ?, 900, 'team', ?, 0, 'main', ?)",
                  (repo_id, CHAT, f"extra{repo_id}", iso(START)))



def test_demo_chat_gets_the_morning_digest_too(ctx):
    to_nine(ctx)
    fill(ctx)
    with ctx.db.tx() as c:
        c.execute("UPDATE chat SET digest_date = NULL, demo = 1")
    run_due(ctx)
    assert ctx.bot.posted
