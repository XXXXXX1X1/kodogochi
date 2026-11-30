"""Сообщения по правилам питомца: PR, ревью, merge, пятница, спячка. Полный путь: вебхук, правила, очередь, подпись."""
import asyncio

from kodogochi import engine
from kodogochi import rules as R
from kodogochi.messages import compose

from .conftest import CHAT, START, ci, post_event, pr_event, push, review


def deliver(ctx):
    asyncio.run(ctx.notifier.run_once())


def tick(ctx):
    with ctx.db.tx() as c:
        engine.tick_team(c, CHAT, ctx.clock.now(), ctx.rules)


def open_pr(client, title="Страница заказа", number=7):
    event = pr_event("opened", number=number)
    event["pull_request"]["title"] = title
    post_event(client, "pull_request", event)


def overdue(client, ctx, title="Страница заказа"):
    open_pr(client, title)
    ctx.clock.advance(hours=50)
    tick(ctx)
    deliver(ctx)


def test_overdue_pr_names_pr_author_and_wait_with_sad_avatar(client, ctx):
    overdue(client, ctx)
    (_, text), = ctx.sender.sent
    assert ctx.sender.avatars == ["sad"]
    assert 'href="https://github.com/team/project/pull/7"' in text and "PR #7</a> «Страница заказа» в team/project" in text
    assert "ждёт ревью уже 2 д 2 ч" in text and "Автор: alice" in text and "Бублик грустит" in text


def test_review_message_says_who_reviewed_and_how_long_it_waited(client, ctx):
    overdue(client, ctx)
    post_event(client, "pull_request_review", review(reviewer="bob"))
    deliver(ctx)
    text = ctx.sender.sent[-1][1]
    assert ctx.sender.avatars[-1] == "proud" and "Ревью сделал bob" in text and "Ждал 2 д 2 ч" in text
    assert "«Страница заказа»" in text


def test_merge_message_says_who_merged(client, ctx):
    overdue(client, ctx)
    post_event(client, "pull_request", pr_event("closed", merged=True, merger="carol"))
    deliver(ctx)
    text = ctx.sender.sent[-1][1]
    assert ctx.sender.avatars[-1] == "proud" and "приняли. Принял carol" in text and "Ждал ревью 2 д 2 ч" in text


def test_quick_review_is_silent(client, ctx):
    open_pr(client)
    ctx.clock.advance(hours=3)
    post_event(client, "pull_request_review", review(reviewer="bob"))
    deliver(ctx)
    assert ctx.sender.sent == []


def test_pr_title_is_escaped(client, ctx):
    overdue(client, ctx, title="<b>Хак</b> & Co")
    text = ctx.sender.sent[0][1]
    assert "&lt;b&gt;Хак&lt;/b&gt; &amp; Co" in text and "<b>Хак</b>" not in text


def test_friday_push_names_branch_sha_pusher_and_time(client, ctx):
    ctx.clock.advance(days=4, hours=9)  # пятница, 19:00 по Новосибирску
    post_event(client, "push", push(after="abcdef1" + "0" * 33, sender="Bob"))
    deliver(ctx)
    (_, text), = ctx.sender.sent
    assert ctx.sender.avatars == ["panic"]
    assert "(19:00)" in text and "ветку main team/project" in text and "<code>abcdef1</code> от Bob" not in text
    assert "<code>abcdef1</code> от bob" in text


def test_sleep_message_says_for_how_long_and_where(ctx):
    ctx.clock.advance(days=7)
    tick(ctx)
    deliver(ctx)
    (_, text), = ctx.sender.sent
    assert ctx.sender.avatars == ["sleeping"]
    assert "Бублик засыпает" in text and "уже 7 д. нет новых правок в team/project" in text


def test_death_message_links_memorial_and_uses_dead_avatar(client, ctx):
    post_event(client, "workflow_run", ci("failure", 1))
    ctx.clock.advance(days=5)
    tick(ctx)
    deliver(ctx)
    text = ctx.sender.sent[-1][1]
    assert ctx.sender.avatars[-1] == "dead" and "Здесь покоится Бублик" in text and "5 д," in text
    assert 'href="https://pet.test/p/slug1001"' in text


def test_batch_trimmed_to_caption_limit_rest_goes_next(ctx):
    events = [("pr_overdue", {"pr_number": n, "pr_title": "т" * 100, "repo": "team/project", "pr_wait_hours": 50,
                              "pr_author": "alice", "pr_url": f"https://github.com/team/project/pull/{n}"})
              for n in range(1, 8)]
    text, avatar, used = compose(events, "Бублик", lambda login: login, "https://pet.test")
    assert len(text) <= 1024 and 1 < used < 7 and avatar == "sad"


def test_oversized_pending_events_are_all_delivered_in_several_messages(ctx):
    for n in range(1, 8):
        with ctx.db.tx() as c:
            c.execute("INSERT INTO pull_request (repo_id, number, chat_id, author_login, title, opened_at, updated_at,"
                      " state, eligible_since) VALUES (42, ?, ?, 'alice', ?, ?, ?, 'open', ?)",
                      (n, CHAT, "т" * 100, START.isoformat(), START.isoformat(), START.isoformat()))
            engine.record(c, CHAT, [R.Effect("pr_overdue", f"o{n}", person="alice",
                                             facts={"repo_id": 42, "pr_number": n, "pr_wait_hours": 50})],
                          ctx.clock.now())
    deliver(ctx)
    assert len(ctx.sender.sent) >= 2 and all(len(t) <= 1024 for _, t in ctx.sender.sent)
    sent = ",".join(t for _, t in ctx.sender.sent)
    assert all(f"PR #{n}</a>" in sent for n in range(1, 8))
    assert ctx.db.one("SELECT COUNT(*) n FROM notification WHERE status = 'sent'")["n"] == 7



def make_demo(ctx):
    with ctx.db.tx() as c:
        c.execute("UPDATE chat SET demo = 1 WHERE chat_id = ?", (CHAT,))


def open_sim_pr(client, persona, number=9):
    event = pr_event("opened", number=number, author="kodogochi-demo-bot[bot]")
    event["pull_request"]["title"] = "Страница профиля"
    event["pull_request"]["body"] = f"Добавляет страницу.\n\nАвтор: {persona}, вымышленный персонаж демо-команды."
    post_event(client, "pull_request", event)
    deliver(ctx_of(client))


def ctx_of(client):
    return client.app.state.ctx


def test_demo_pr_opening_is_announced_with_gender(client, ctx):
    make_demo(ctx)
    for number, persona, verb in ((9, "Аня Смирнова", "открыла"), (10, "Вика Лебедева", "открыла"),
                                  (11, "Петя Волков", "открыл")):
        open_sim_pr(client, persona, number)
        _, text = ctx.sender.sent[-1]
        assert f"{persona} {verb} " in text and f"PR #{number}</a> «Страница профиля»" in text
        assert text.endswith(", жду ревью.")
    assert ctx.sender.avatars == ["thinking"] * 3


def test_pr_opening_is_silent_in_normal_chats_and_for_real_authors(client, ctx):
    open_sim_pr(client, "Аня Смирнова")  # чат не демо
    make_demo(ctx)
    open_pr(client, number=12)           # PR настоящей команды: в теле нет строки симулятора
    assert ctx.sender.sent == []


def test_demo_pr_names_personas_not_the_app_bot(client, ctx):
    make_demo(ctx)
    open_sim_pr(client, "Аня Смирнова")
    assert ctx.db.one("SELECT author_login FROM pull_request WHERE number = 9")["author_login"] == "Аня Смирнова"
    with ctx.db.tx() as c:  # PR уже просрочен: о слиянии питомец сообщает
        c.execute("UPDATE pull_request SET last_penalty_day = 1 WHERE number = 9")
    event = pr_event("closed", number=9, author="kodogochi-demo-bot[bot]", merged=True,
                     merger="kodogochi-demo-bot[bot]")
    event["pull_request"]["body"] = "Добавляет страницу.\n\nАвтор: Аня Смирнова, вымышленный персонаж демо-команды."
    post_event(client, "pull_request", event)
    deliver(ctx)
    _, text = ctx.sender.sent[-1]
    assert "Принял Петя Волков." in text and "[bot]" not in text
