import asyncio
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError

from kodogochi import bot as B
from kodogochi import engine
from kodogochi.db import load_pet
from kodogochi.incidents import IncidentService

from .conftest import CHAT, INSTALLATION, ci, post_event, sha
from .support import GOOD, FakeClaude, api_error, claude_script, commit_json, register_failure

FIX_AUTHOR = "bob"


def settle(ctx):
    asyncio.run(ctx.incidents.drain())


def fail(client, gh, n, *, workflow_id=555, commits=None, **kw):
    """Красный запуск n на main: вебхук плюс данные GitHub, которые потом прочитает фоновая задача."""
    base = kw.pop("base", sha(1))
    register_failure(gh, n, base=base, commits=commits if commits is not None else [commit_json(n)])
    return post_event(client, "workflow_run", ci("failure", n, workflow_id=workflow_id, **kw))


def baseline(client):
    post_event(client, "workflow_run", ci("success", 1))


def history(ctx):
    return [(op, avatar) for op, _, _, avatar in ctx.bot.history]


def only_message(ctx):
    (mid, msg), = ctx.bot.posted.items()
    return mid, msg


@pytest.fixture
def claude(ctx):
    ctx.analyst.client = FakeClaude(claude_script())
    return ctx.analyst.client


def good_commit_for_fix(gh, n=3):
    gh.commits[sha(n)] = commit_json(n, login=FIX_AUTHOR, subject="fix: вернул вычитание скидки",
                                     files=[{"filename": "pricing.py", "status": "modified",
                                             "patch": "-    return price\n+    return price - discount"}])


# ---------- падение и разбор ----------

def test_red_run_sends_thinking_photo_then_edits_into_analysis(client, ctx, gh, claude):
    baseline(client)
    fail(client, gh, 2)
    assert ctx.bot.posted == {}  # вебхук сам ничего не шлёт, работает фоновая задача
    settle(ctx)
    assert history(ctx) == [("send_photo", "thinking"), ("edit_message_media", "sick")]
    first, final = ctx.bot.history[0][2], ctx.bot.history[1][2]
    assert "Лог и коммиты читаются" in first and "Бублик заболел" in first
    assert "Тест test_total_with_discount получает 100 вместо 90" in final and "Уверенность: высокая" in final
    assert "pricing.py:42" in final and "pytest tests/test_pricing.py" in final and "(alice)" in final
    assert f"/commit/{sha(2)}" in final and len(final) <= 1024
    _, msg = only_message(ctx)
    buttons = [b.text for row in msg["markup"].inline_keyboard for b in row]
    assert buttons == ["Лог", "Дифф", "Я чиню", "Флак"]
    row = ctx.db.one("SELECT * FROM incident")
    assert (row["status"], row["culprit_sha"], row["failed_step"], row["category"]) == ("open", sha(2), "Run tests", "test")
    assert row["shown_rev"] == row["rev"] and "assert 100 == 90" in row["log_tail"]
    assert len(claude.requests) == 1


def test_base_commit_comes_from_last_green_run(client, ctx, gh, claude):
    baseline(client)
    fail(client, gh, 2)
    settle(ctx)
    assert ("GET", f"/repos/team/project/compare/{sha(1)}...{sha(2)}") in gh.calls


def test_unsure_analysis_gets_worried_avatar(client, ctx, gh):
    ctx.analyst.client = FakeClaude(claude_script({**GOOD, "confidence": "low"}))
    baseline(client)
    fail(client, gh, 2)
    settle(ctx)
    assert history(ctx)[-1] == ("edit_message_media", "worried")


def test_repeat_failure_edits_same_message_with_attempt_number(client, ctx, gh, claude):
    baseline(client)
    fail(client, gh, 2)
    settle(ctx)
    mid, _ = only_message(ctx)
    fail(client, gh, 3)
    settle(ctx)
    assert list(ctx.bot.posted) == [mid]
    assert "попытка 2" in ctx.bot.posted[mid]["caption"] and "всё ещё болеет" in ctx.bot.posted[mid]["caption"]
    assert ctx.db.one("SELECT attempts FROM incident")["attempts"] == 2
    assert ctx.db.one("SELECT COUNT(*) n FROM incident")["n"] == 1


def test_fourth_failure_is_counted_but_not_analysed_again(client, ctx, gh, claude):
    baseline(client)
    for n in (2, 3, 4, 5):
        fail(client, gh, n)
        settle(ctx)
    assert len(claude.requests) == 3
    assert "попытка 4" in only_message(ctx)[1]["caption"]
    assert ctx.db.one("SELECT avatar FROM incident")["avatar"] == "very_sick"


def test_old_run_never_rolls_incident_back(client, ctx, gh, claude):
    fail(client, gh, 10, base=None)
    settle(ctx)
    before = ctx.db.one("SELECT rev FROM incident")["rev"]
    post_event(client, "workflow_run", ci("success", 9))
    assert ctx.db.one("SELECT status, rev FROM incident")["status"] == "open"
    assert ctx.db.one("SELECT rev FROM incident")["rev"] == before


def test_each_workflow_has_own_incident_and_pet_counts_earliest_red(client, ctx, gh, claude):
    fail(client, gh, 2, workflow_id=1, base=None)
    ctx.clock.advance(days=2)
    fail(client, gh, 3, workflow_id=2, base=None)
    settle(ctx)
    assert len(ctx.bot.posted) == 2
    with ctx.db.tx() as c:
        engine.tick_team(c, CHAT, ctx.clock.now(), ctx.rules)
    assert load_pet(ctx.db.conn, CHAT).health == 60  # двое суток от самого раннего красного


def test_health_step_edits_open_message_once_per_step_and_death_has_own_message(client, ctx, gh, claude):
    demo_rules = replace(ctx.rules, red_step_minutes=10)
    fail(client, gh, 2, base=None)
    settle(ctx)

    def tick_and_settle():
        with ctx.db.tx() as c:
            engine.tick_team(c, CHAT, ctx.clock.now(), demo_rules)
        settle(ctx)
        return len(ctx.bot.history)

    before = len(ctx.bot.history)
    assert tick_and_settle() == before  # ступени ещё нет
    ctx.clock.advance(minutes=10)
    assert tick_and_settle() == before + 1
    _, msg = only_message(ctx)
    assert "здоровье 80/100" in msg["caption"] and msg["avatar"] == "sick"
    ctx.clock.advance(minutes=5)
    assert tick_and_settle() == before + 1  # та же ступень: без новой правки
    ctx.clock.advance(minutes=15)
    assert tick_and_settle() == before + 2
    _, msg = only_message(ctx)
    assert "здоровье 40/100" in msg["caption"] and msg["avatar"] == "very_sick"
    ctx.clock.advance(minutes=20)
    tick_and_settle()
    _, msg = only_message(ctx)
    assert msg["avatar"] == "dead" and "не с нами" in msg["caption"]
    assert len(ctx.bot.posted) == 1  # ступени только правят сообщение


# ---------- починка ----------

def test_green_run_rewrites_message_with_who_fixed_commit_and_downtime(client, ctx, gh, claude):
    baseline(client)
    fail(client, gh, 2)
    settle(ctx)
    ctx.clock.advance(minutes=34)
    good_commit_for_fix(gh)
    post_event(client, "workflow_run", ci("success", 3, head_sha=sha(3), actor="carol"))
    settle(ctx)
    mid, msg = only_message(ctx)
    text = msg["caption"]
    assert msg["avatar"] == "proud" and "Бублик выздоровел" in text
    assert "Починил bob коммитом" in text and "fix: вернул вычитание скидки" in text  # автор коммита, а не actor
    assert "Причиной был" in text and "(alice)" in text and "Простой: 34 мин" in text
    assert [b.text for row in msg["markup"].inline_keyboard for b in row] == ["Дифф починки"]
    (reply,) = ctx.bot.replies
    assert reply["reply_to"] == mid and reply["text"] == f"Что изменилось: {PHRASE_TEXT}"
    row = ctx.db.one("SELECT * FROM incident")
    assert (row["status"], row["fix_sha"], row["fix_author"]) == ("resolved", sha(3), "bob")
    assert load_pet(ctx.db.conn, CHAT).ci_state == "green"


PHRASE_TEXT = "Вернули вычитание скидки в apply_discount"


def test_changed_phrase_falls_back_to_commit_message_without_claude(client, ctx, gh):
    baseline(client)
    fail(client, gh, 2)
    settle(ctx)
    good_commit_for_fix(gh)
    post_event(client, "workflow_run", ci("success", 3, head_sha=sha(3)))
    settle(ctx)
    assert ctx.bot.replies[0]["text"] == "Что изменилось: fix: вернул вычитание скидки (по сообщению коммита)"


def test_rerun_of_same_commit_is_reported_as_flaky_fix(client, ctx, gh, claude):
    baseline(client)
    fail(client, gh, 2)
    settle(ctx)
    post_event(client, "workflow_run", ci("success", 2, attempt=2, head_sha=sha(2)))
    settle(ctx)
    text = only_message(ctx)[1]["caption"]
    assert "перезапуск помог, похоже на флак" in text and "с попытки 2" in text and "Починил" not in text
    assert ctx.bot.replies == [] and ctx.db.one("SELECT fix_rerun FROM incident")["fix_rerun"] == 1


def test_fix_is_still_shown_when_github_cannot_describe_commit(client, ctx, gh, claude):
    baseline(client)
    fail(client, gh, 2)
    settle(ctx)
    post_event(client, "workflow_run", ci("success", 3, head_sha=sha(3), subject="fix: правка", author="Боб Б"))
    settle(ctx)  # /commits/<sha> нет в FakeGitHub: 404
    text = only_message(ctx)[1]["caption"]
    assert "Починил Боб Б коммитом" in text and "fix: правка" in text
    assert ctx.bot.replies[0]["text"].startswith("Что изменилось: fix: правка")


def test_other_workflow_still_red_keeps_pet_sick(client, ctx, gh, claude):
    fail(client, gh, 2, workflow_id=1, base=None)
    fail(client, gh, 3, workflow_id=2, base=None)
    settle(ctx)
    post_event(client, "workflow_run", ci("success", 4, workflow_id=1, head_sha=sha(4)))
    settle(ctx)
    texts = [m["caption"] for m in ctx.bot.posted.values()]
    mine = next(t for t in texts if "снова зелёный" in t)
    assert "красных workflow осталось 1" in mine
    assert load_pet(ctx.db.conn, CHAT).ci_state == "red"


def test_revival_after_death_uses_revived_avatar(client, ctx, gh, claude):
    fail(client, gh, 2, base=None)
    settle(ctx)
    ctx.clock.advance(days=5, minutes=1)
    with ctx.db.tx() as c:
        engine.tick_team(c, CHAT, ctx.clock.now(), ctx.rules)
    assert load_pet(ctx.db.conn, CHAT).dead
    post_event(client, "workflow_run", ci("success", 3, head_sha=sha(3)))
    settle(ctx)
    _, msg = only_message(ctx)
    assert msg["avatar"] == "revived" and "воскрес" in msg["caption"]


def test_new_failure_while_pet_dead_shows_dead_avatar(client, ctx, gh, claude):
    fail(client, gh, 2, workflow_id=1, base=None)
    settle(ctx)
    ctx.clock.advance(days=5, minutes=1)
    with ctx.db.tx() as c:
        engine.tick_team(c, CHAT, ctx.clock.now(), ctx.rules)
    fail(client, gh, 3, workflow_id=2, base=None)
    settle(ctx)
    newest = max(ctx.bot.posted)
    assert ctx.bot.posted[newest]["avatar"] == "dead" and "не с нами" in ctx.bot.posted[newest]["caption"]


def test_fixed_before_anyone_saw_it_posts_nothing(client, ctx, gh, claude):
    fail(client, gh, 2, base=None)
    post_event(client, "workflow_run", ci("success", 3, head_sha=sha(3)))
    settle(ctx)
    assert ctx.bot.posted == {} and ctx.db.one("SELECT status FROM incident")["status"] == "resolved"
    assert claude.requests == []


# ---------- деградация ----------

def test_no_claude_key_gives_template_with_facts_and_note(client, ctx, gh):
    baseline(client)
    fail(client, gh, 2)
    settle(ctx)
    text = only_message(ctx)[1]["caption"]
    assert "Разбор без ИИ: Claude сейчас недоступен" in text and "Упал шаг «Run tests» в job test" in text
    assert "assert 100 == 90" in text and "tests/test_pricing.py:18" in text and "(alice)" in text
    assert ctx.bot.posted and ctx.db.one("SELECT analysis FROM incident")["analysis"] is None


def test_claude_error_timeout_and_refusal_give_template(client, ctx, gh):
    baseline(client)
    ctx.analyst.client = FakeClaude(api_error())
    fail(client, gh, 2)
    settle(ctx)
    assert "Claude сейчас недоступен" in only_message(ctx)[1]["caption"]


def test_private_chat_is_not_sent_to_claude(client, ctx, gh, claude):
    with ctx.db.tx() as c:
        c.execute("UPDATE chat SET llm_mode = 'template'")
    baseline(client)
    fail(client, gh, 2)
    settle(ctx)
    assert claude.requests == [] and "не уходит в Claude" in only_message(ctx)[1]["caption"]


def test_first_private_repo_switches_chat_to_template_mode(ctx):
    info = {"id": 99, "name": "secret", "owner": {"login": "team"}, "private": True, "default_branch": "main"}
    with ctx.db.tx() as c:
        engine.add_repo(c, CHAT, 900, info, [], ctx.clock.now())
    assert ctx.db.one("SELECT llm_mode FROM chat")["llm_mode"] == "template"
    with ctx.db.tx() as c:
        c.execute("UPDATE chat SET llm_mode = 'full'")  # админ включил /deep on
        engine.add_repo(c, CHAT, 900, {**info, "id": 100, "name": "secret2"}, [], ctx.clock.now())
    assert ctx.db.one("SELECT llm_mode FROM chat")["llm_mode"] == "full"


def test_github_unavailable_means_no_claude_call_and_honest_note(client, ctx, gh, claude):
    baseline(client)
    fail(client, gh, 2)
    gh.fail_paths["/repos/"] = 500
    settle(ctx)
    text = only_message(ctx)[1]["caption"]
    assert claude.requests == [] and "GitHub не отдал ни лог, ни коммиты" in text


def test_log_unavailable_is_said_in_message(client, ctx, gh, claude):
    baseline(client)
    fail(client, gh, 2)
    gh.log_status[9000] = 404
    settle(ctx)
    assert "GitHub не отдал лог шага" in only_message(ctx)[1]["caption"]
    assert ctx.db.one("SELECT log_tail FROM incident")["log_tail"] is None


def test_budget_exhausted_gives_template(client, ctx, gh, claude):
    ctx.budget.daily_usd = 0
    baseline(client)
    fail(client, gh, 2)
    settle(ctx)
    assert claude.requests == [] and "дневной лимит" in only_message(ctx)[1]["caption"]


# ---------- Telegram ----------

def test_telegram_outage_is_retried_after_backoff_without_duplicates(client, ctx, gh, claude):
    baseline(client)
    ctx.bot.fail["send_photo"] = TelegramNetworkError(method=None, message="boom")
    fail(client, gh, 2)
    settle(ctx)
    assert ctx.bot.posted == {} and ctx.db.one("SELECT shown_rev, rev FROM incident")["shown_rev"] == 0
    settle(ctx)  # сразу повторять не надо
    assert ctx.bot.calls.count("send_photo") == 1
    ctx.clock.advance(seconds=61)
    settle(ctx)
    assert len(ctx.bot.posted) == 1 and "Уверенность" in only_message(ctx)[1]["caption"]


def test_deleted_message_is_replaced_with_new_one(client, ctx, gh, claude):
    baseline(client)
    ctx.bot.fail["edit_message_media"] = TelegramBadRequest(method=None, message="Bad Request: message to edit not found")
    fail(client, gh, 2)
    settle(ctx)
    ctx.clock.advance(seconds=61)
    settle(ctx)
    assert len(ctx.bot.posted) == 2
    assert "Уверенность" in ctx.bot.posted[max(ctx.bot.posted)]["caption"]


def test_not_modified_is_not_an_error(client, ctx, gh, claude):
    baseline(client)
    ctx.bot.fail["edit_message_media"] = TelegramBadRequest(method=None, message="Bad Request: message is not modified")
    fail(client, gh, 2)
    settle(ctx)
    assert ctx.db.one("SELECT shown_rev, rev FROM incident")["shown_rev"] == 1


def test_edits_in_one_chat_are_spaced_by_three_seconds(client, ctx, gh, claude):
    baseline(client)
    fail(client, gh, 2)
    settle(ctx)
    assert ctx.slept == []
    iid = ctx.db.one("SELECT id FROM incident")["id"]
    ctx.incidents.mark_fixing(iid, CHAT, 5, "Саша")
    settle(ctx)
    assert ctx.slept == [pytest.approx(3.0)]


def test_without_avatar_files_message_is_plain_text(client, ctx, gh, claude, tmp_path):
    ctx.avatars.directory = tmp_path
    baseline(client)
    fail(client, gh, 2)
    settle(ctx)
    assert history(ctx) == [("edit_message_text", None)] and not only_message(ctx)[1]["photo"]
    assert "Уверенность" in only_message(ctx)[1]["caption"] and ctx.bot.calls[0] == "send_message"


def test_file_id_is_cached_after_first_upload(client, ctx, gh, claude):
    baseline(client)
    fail(client, gh, 2, workflow_id=1)
    settle(ctx)
    assert ctx.db.meta("file_id:thinking") == "fid-thinking"
    fail(client, gh, 3, workflow_id=2)
    settle(ctx)
    firsts = [h for h in ctx.bot.history if h[0] == "send_photo"]
    assert [h[3] for h in firsts] == ["thinking", "fid-thinking"]  # второй раз без загрузки файла


def test_daily_cap_of_twenty_incident_messages_per_chat(client, ctx, gh):
    for wf in range(1, 22):
        post_event(client, "workflow_run", ci("failure", 1, workflow_id=wf))
    settle(ctx)
    assert len(ctx.bot.posted) == 20
    assert ctx.db.one("SELECT COUNT(*) n FROM incident WHERE suppressed = 1")["n"] == 1
    assert ctx.db.one("SELECT COUNT(*) n FROM incident")["n"] == 21


def test_unfinished_work_survives_restart(client, ctx, gh, claude):
    baseline(client)
    fail(client, gh, 2)
    ctx.incidents = IncidentService(ctx)  # процесс перезапустили, вебхук уже в базе
    ctx.incidents.sleep = lambda s: asyncio.sleep(0)
    settle(ctx)
    assert "Уверенность" in only_message(ctx)[1]["caption"]


# ---------- кнопки ----------

def open_incident(client, ctx, gh):
    baseline(client)
    fail(client, gh, 2)
    settle(ctx)
    return ctx.db.one("SELECT id FROM incident")["id"]


def test_log_button_returns_tail_only_for_own_chat(client, ctx, gh, claude):
    iid = open_incident(client, ctx, gh)
    text = ctx.incidents.log_text(iid, CHAT)
    assert text.startswith("<pre>") and "assert 100 == 90" in text and "Прогон на GitHub" in text
    assert ctx.incidents.log_text(iid, -999) is None


def test_fix_button_marks_and_unmarks(client, ctx, gh, claude):
    iid = open_incident(client, ctx, gh)
    assert ctx.incidents.mark_fixing(iid, CHAT, 5, "Саша <b>") == "Записал: чинишь ты"
    settle(ctx)
    assert "🔧 Чинит: Саша &lt;b&gt;" in only_message(ctx)[1]["caption"]
    ctx.incidents.mark_fixing(iid, CHAT, 6, "Маша")
    settle(ctx)
    assert "Чинит: Маша" in only_message(ctx)[1]["caption"]
    assert ctx.incidents.mark_fixing(iid, CHAT, 6, "Маша") == "Отметку сняли"
    settle(ctx)
    assert "Чинит" not in only_message(ctx)[1]["caption"]


def test_flaky_button_stops_health_penalty_and_can_be_undone(client, ctx, gh, claude):
    iid = open_incident(client, ctx, gh)
    ctx.clock.advance(days=2)
    assert "здоровье не трогаю" in ctx.incidents.mark_flaky(iid, CHAT)
    settle(ctx)
    pet = load_pet(ctx.db.conn, CHAT)
    assert pet.ci_state == "green" and pet.health == 100
    assert "Отмечено как флак" in only_message(ctx)[1]["caption"]
    assert [b.text for row in only_message(ctx)[1]["markup"].inline_keyboard for b in row][-1] == "Не флак"
    ctx.incidents.mark_flaky(iid, CHAT)
    with ctx.db.tx() as c:
        engine.tick_team(c, CHAT, ctx.clock.now(), ctx.rules)
    pet = load_pet(ctx.db.conn, CHAT)
    assert pet.ci_state == "red" and pet.health == 60


def test_buttons_on_closed_incident_say_so(client, ctx, gh, claude):
    iid = open_incident(client, ctx, gh)
    post_event(client, "workflow_run", ci("success", 3, head_sha=sha(3)))
    assert ctx.incidents.mark_fixing(iid, CHAT, 5, "Саша") is None
    assert ctx.incidents.mark_flaky(iid, CHAT) is None


class Cb:
    def __init__(self, data, chat=CHAT):
        self.data, self.answers, self.sent = data, [], []
        self.from_user = SimpleNamespace(id=5, first_name="Саша")

        async def reply(text, **kw):
            self.sent.append(text)
        self.message = SimpleNamespace(chat=SimpleNamespace(id=chat), reply=reply)

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, show_alert))


def test_button_handler_routes_callbacks(client, ctx, gh, claude):
    iid = open_incident(client, ctx, gh)
    cb = Cb(f"inc:log:{iid}")
    asyncio.run(B.incident_button(cb, ctx))
    assert cb.sent and cb.sent[0].startswith("<pre>")
    cb = Cb(f"inc:fix:{iid}")
    asyncio.run(B.incident_button(cb, ctx))
    assert cb.answers == [("Записал: чинишь ты", False)]
    cb = Cb(f"inc:flaky:{iid + 99}")
    asyncio.run(B.incident_button(cb, ctx))
    assert cb.answers == [("Инцидент уже закрыт", True)]
    ctx.db.conn.execute("UPDATE incident SET log_tail = NULL")
    cb = Cb(f"inc:log:{iid}")
    asyncio.run(B.incident_button(cb, ctx))
    assert cb.answers[0][1] is True and cb.sent == []


# ---------- /pet, /deep ----------

class Msg:
    def __init__(self, ctx, args=None, user=7):
        self.chat = SimpleNamespace(id=CHAT)
        self.from_user = SimpleNamespace(id=user, first_name="Аня")
        self.bot = ctx.bot
        self.args = args
        self.replies, self.answers = [], []

    async def reply(self, text, **kw):
        self.replies.append(text)

    async def answer(self, text, **kw):
        self.answers.append(text)


def test_pet_card_is_photo_with_incidents_and_bars(client, ctx, gh, claude):
    open_incident(client, ctx, gh)
    ctx.clock.advance(days=3)
    with ctx.db.tx() as c:
        engine.tick_team(c, CHAT, ctx.clock.now(), ctx.rules)
    msg = Msg(ctx)
    asyncio.run(B.group_pet(msg, ctx))
    card = next(p for p in ctx.bot.posted.values() if p["avatar"] == "very_sick")
    assert "Здоровье ████░░░░░░ 40/100" in card["caption"]
    assert "Открытые инциденты: 1" in card["caption"] and "Тест test_total_with_discount" in card["caption"]
    assert B.pet_card(ctx, CHAT)[2] == "very_sick"


def test_deep_command_toggles_llm_mode_for_admins_only(ctx):
    asyncio.run(B.group_deep(Msg(ctx, user=99), SimpleNamespace(args="on"), ctx))
    assert ctx.db.one("SELECT llm_mode FROM chat")["llm_mode"] == "full"
    msg = Msg(ctx)
    asyncio.run(B.group_deep(msg, SimpleNamespace(args="off"), ctx))
    assert ctx.db.one("SELECT llm_mode FROM chat")["llm_mode"] == "template" and "Выключил" in msg.replies[0]
    msg = Msg(ctx)
    asyncio.run(B.group_deep(msg, SimpleNamespace(args=None), ctx))
    assert "выключен" in msg.replies[0]
    asyncio.run(B.group_deep(msg, SimpleNamespace(args="on"), ctx))
    assert ctx.db.one("SELECT llm_mode FROM chat")["llm_mode"] == "full" and "уходят в Claude" in msg.replies[-1]


# ---------- база инцидентов, очистка, запуск ----------

def test_last_green_picks_latest_success_before_the_red_run(client, ctx):
    from kodogochi import incident_db
    for n, attempt in ((1, 1), (3, 1), (3, 2), (5, 1)):
        post_event(client, "workflow_run", ci("success", n, attempt=attempt, head_sha=sha(n * 10 + attempt)))
    last = lambda n, a: incident_db.last_green(ctx.db.conn, 42, 555, n, a)  # noqa: E731
    assert last(4, 1) == sha(32) and last(3, 2) == sha(31) and last(1, 1) is None and last(9, 1) == sha(51)


def test_daily_cap_counts_by_chat_local_day(client, ctx):
    from kodogochi import incident_db
    with ctx.db.tx() as c:
        for i in range(20):
            c.execute("INSERT INTO incident (chat_id, repo_id, workflow_id, workflow_name, branch, status, opened_at,"
                      " run_id, run_number, run_attempt, head_sha) VALUES (?, 42, ?, 'x', 'main', 'resolved', ?, 1, 1,"
                      " 1, 'a')", (CHAT, 1000 + i, ctx.clock.now().isoformat()))
        assert incident_db.count_today(c, CHAT, "Asia/Novosibirsk", ctx.clock.now()) == 20
        # через 15 часов в Новосибирске уже следующие сутки
        assert incident_db.count_today(c, CHAT, "Asia/Novosibirsk", ctx.clock.now() + timedelta(hours=15)) == 0


def test_purge_drops_old_log_tails_and_old_resolved_incidents(client, ctx, gh, claude):
    from kodogochi.app import purge
    open_incident(client, ctx, gh)
    ctx.clock.advance(days=8)
    purge(ctx)
    assert ctx.db.one("SELECT log_tail FROM incident")["log_tail"] is None
    post_event(client, "workflow_run", ci("success", 3, head_sha=sha(3)))
    ctx.clock.advance(days=31)
    purge(ctx)
    assert ctx.db.one("SELECT COUNT(*) n FROM incident")["n"] == 0


def test_purge_and_backup_jobs_run_on_the_event_loop(ctx):
    """Обычная функция ушла бы в поток APScheduler и делила бы одно соединение SQLite с циклом событий."""
    import threading
    from kodogochi import app as app_module
    seen = []
    original = app_module.purge
    app_module.purge = lambda c: seen.append(threading.current_thread())
    try:
        asyncio.run(app_module.purge_job(ctx))
    finally:
        app_module.purge = original
    assert asyncio.iscoroutinefunction(app_module.backup_job) and seen == [threading.main_thread()]


def test_app_starts_background_loops_and_serves_avatars(ctx):
    from fastapi.testclient import TestClient
    from kodogochi.app import create_app
    ctx.bot = None  # без токена бот не стартует: проверяем остальные фоновые задачи
    with TestClient(create_app(ctx.settings, ctx=ctx, background=True)) as tc:
        assert tc.get("/healthz").status_code == 200
        pic = tc.get("/static/pet/thinking.png")
        assert pic.status_code == 200 and pic.headers["content-type"] == "image/png"
        assert tc.get("/static/pet/../../settings.py").status_code in (400, 404)


def test_secret_in_commit_subject_never_reaches_chat(client, ctx, gh):
    baseline(client)
    fail(client, gh, 2)
    settle(ctx)
    post_event(client, "workflow_run", ci("success", 3, head_sha=sha(3), subject="fix: token=abc123SECRET"))
    settle(ctx)
    texts = [only_message(ctx)[1]["caption"], ctx.bot.replies[0]["text"]]
    assert all("abc123SECRET" not in t for t in texts) and "[скрыто]" in texts[0]


# ---------- ревью: доставка, повторы, ложные счётчики ----------

def test_blocked_chat_keeps_incident_unshown_until_unblocked(client, ctx, gh, claude):
    baseline(client)
    with ctx.db.tx() as c:
        c.execute("UPDATE chat SET delivery_blocked = 1 WHERE chat_id = ?", (CHAT,))
    fail(client, gh, 2)
    settle(ctx)
    row = ctx.db.one("SELECT rev, shown_rev FROM incident")
    assert row["shown_rev"] < row["rev"] and not ctx.bot.posted and claude.requests == []
    with ctx.db.tx() as c:
        c.execute("UPDATE chat SET delivery_blocked = 0 WHERE chat_id = ?", (CHAT,))
    settle(ctx)
    assert only_message(ctx)[1]["avatar"] is not None and claude.requests
    row = ctx.db.one("SELECT rev, shown_rev FROM incident")
    assert row["rev"] == row["shown_rev"]


def test_forbidden_first_send_does_not_spend_analysis_or_lose_incident(client, ctx, gh, claude):
    baseline(client)
    ctx.bot.fail["send_photo"] = TelegramForbiddenError(method=None, message="Forbidden: bot was kicked")
    fail(client, gh, 2)
    settle(ctx)
    row = ctx.db.one("SELECT tg_message_id, analyses, rev, shown_rev FROM incident")
    assert row["tg_message_id"] is None and row["analyses"] == 0 and row["shown_rev"] < row["rev"]
    assert claude.requests == [] and ctx.db.one("SELECT delivery_blocked FROM chat")["delivery_blocked"] == 1
    with ctx.db.tx() as c:
        c.execute("UPDATE chat SET delivery_blocked = 0 WHERE chat_id = ?", (CHAT,))
    settle(ctx)
    assert only_message(ctx)[1]["avatar"] in ("worried", "sad", "sick", "very_sick") and claude.requests


def test_flaky_marked_incident_does_not_keep_resolved_card_red(client, ctx, gh, claude):
    fail(client, gh, 2, workflow_id=1, base=None)
    fail(client, gh, 3, workflow_id=2, base=None)
    settle(ctx)
    other = ctx.db.one("SELECT id FROM incident WHERE workflow_id = 2")["id"]
    assert ctx.incidents.mark_flaky(other, CHAT) is not None
    post_event(client, "workflow_run", ci("success", 4, workflow_id=1, head_sha=sha(4)))
    settle(ctx)
    mine = next(m["caption"] for m in ctx.bot.posted.values() if "снова зелёный" in m["caption"]
                or "выздоровел" in m["caption"])
    assert "красных workflow осталось" not in mine and "выздоровел" in mine


def test_fix_details_are_retried_after_github_hiccup(client, ctx, gh, claude):
    baseline(client)
    fail(client, gh, 2)
    settle(ctx)
    good_commit_for_fix(gh)
    gh.fail_paths[f"/repos/team/project/commits/{sha(3)}"] = 503
    post_event(client, "workflow_run", ci("success", 3, head_sha=sha(3), subject="fix: x", author="Боб Б"))
    settle(ctx)
    assert ctx.db.one("SELECT fix_resolved FROM incident")["fix_resolved"] == 0 and ctx.bot.replies == []
    assert "Боб Б" in only_message(ctx)[1]["caption"]
    gh.fail_paths.clear()
    ctx.clock.advance(seconds=61)
    settle(ctx)
    assert ctx.db.one("SELECT fix_resolved, fix_author FROM incident")["fix_author"] == "bob"
    assert ctx.bot.replies[0]["text"].startswith("Что изменилось:")


def test_fix_details_give_up_after_deadline(client, ctx, gh, claude):
    baseline(client)
    fail(client, gh, 2)
    settle(ctx)
    gh.fail_paths[f"/repos/team/project/commits/{sha(3)}"] = 503
    post_event(client, "workflow_run", ci("success", 3, head_sha=sha(3), subject="fix: x", author="Боб Б"))
    settle(ctx)
    ctx.clock.advance(hours=2)
    settle(ctx)
    assert ctx.db.one("SELECT fix_resolved FROM incident")["fix_resolved"] == 1
    assert ctx.bot.replies[0]["text"].startswith("Что изменилось: fix: x")


def test_failed_reanalysis_keeps_earlier_analysis_and_log(client, ctx, gh, claude):
    baseline(client)
    fail(client, gh, 2)
    settle(ctx)
    before = ctx.db.one("SELECT analysis, log_tail, job_name, analyses FROM incident")
    assert before["analysis"] and before["log_tail"]
    gh.fail_paths["/repos/"] = 503
    post_event(client, "workflow_run", ci("failure", 2, attempt=2, head_sha=sha(2)))
    settle(ctx)
    after = ctx.db.one("SELECT analysis, log_tail, job_name, analyses, analysis_note FROM incident")
    assert after["analysis"] == before["analysis"] and after["log_tail"] == before["log_tail"]
    assert after["job_name"] == before["job_name"] and after["analyses"] == before["analyses"]
    assert after["analysis_note"] is None


def test_overall_analysis_deadline_falls_back_to_template_with_log(client, ctx, gh, monkeypatch):
    monkeypatch.setattr("kodogochi.incidents.ANALYSIS_DEADLINE", 1.5)
    ctx.analyst.client = FakeClaude("slow")
    baseline(client)
    fail(client, gh, 2)
    settle(ctx)
    row = ctx.db.one("SELECT analysis, analysis_note, log_tail, analyses FROM incident")
    assert row["analysis"] is None and row["analysis_note"] == "unavailable" and row["log_tail"]
    assert row["analyses"] == 1


def test_open_incident_message_is_closed_before_installation_is_removed(client, ctx, gh, claude):
    baseline(client)
    fail(client, gh, 2)
    settle(ctx)
    mid, _ = only_message(ctx)
    r = post_event(client, "installation", {"action": "deleted", "installation": {"id": INSTALLATION}})
    assert r.status_code == 202
    caption = ctx.bot.posted[mid]["caption"]
    assert "больше не следит" in caption and ctx.bot.posted[mid]["markup"] is None
    assert ctx.db.one("SELECT COUNT(*) n FROM incident")["n"] == 0


def test_demo_chat_has_a_higher_daily_incident_cap(client, ctx):
    from kodogochi import incident_db
    assert (incident_db.DAILY_CAP, incident_db.DEMO_DAILY_CAP) == (20, 40)
    with ctx.db.tx() as c:
        c.execute("UPDATE chat SET demo = 1 WHERE chat_id = ?", (CHAT,))
    chat = ctx.db.one("SELECT * FROM chat WHERE chat_id = ?", CHAT)
    repo = ctx.db.one("SELECT * FROM repo WHERE chat_id = ?", CHAT)

    def fail(c, n):
        ev = {"workflow_id": 2000 + n, "workflow_name": "x", "branch": "main", "run_id": n, "run_number": 1,
              "run_attempt": 1, "run_url": None, "head_sha": "a"}
        return incident_db.on_run(c, chat, repo, ev, red=True, revived=False, now=ctx.clock.now())

    with ctx.db.tx() as c:
        for n in range(40):
            fail(c, n)
        assert c.execute("SELECT COUNT(*) FROM incident WHERE suppressed = 1").fetchone()[0] == 0
        fail(c, 40)
        assert c.execute("SELECT COUNT(*) FROM incident WHERE suppressed = 1").fetchone()[0] == 1
