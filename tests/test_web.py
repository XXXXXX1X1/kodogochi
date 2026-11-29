from datetime import timedelta

from kodogochi import engine
from kodogochi.db import load_pet
from kodogochi.db import migrate_chat

from .conftest import CHAT, START, ci, make_chat, post_event, pr_event, review


# ---------- страница и бейдж ----------

def test_page_shows_state_journal_and_only_opted_in_helpers(client, ctx):
    with ctx.db.tx() as c:
        c.execute("INSERT INTO member VALUES (?, 1, 'bob', 'Боб', 1)", (CHAT,))
        c.execute("INSERT INTO member VALUES (?, 2, 'carol', 'Кэрол', 0)", (CHAT,))
    post_event(client, "workflow_run", ci("failure", 1))
    post_event(client, "workflow_run", ci("success", 2, actor="carol"))
    post_event(client, "pull_request", pr_event("opened"))
    post_event(client, "pull_request_review", review(reviewer="bob"))
    html = client.get("/p/slug1001").text
    assert "Бублик" in html and "Сборка не прошла" in html and "PR #7 получил ревью" in html
    assert "Боб" in html and "Кэрол" not in html
    assert "team/project" in html


def test_private_repo_hides_details(client, ctx):
    make_chat(ctx, chat_id=-2002, installation_id=901, repo_id=77, private=True, name="secret")
    with ctx.db.tx() as c:
        engine.record(c, -2002, [engine.R.Effect("pr_merged", "k", helper="bob",
                                                 facts={"repo_id": 77, "pr_number": 3})], ctx.clock.now())
    html = client.get("/p/slug2002").text
    assert "PR принят" in html and "#3" not in html and "github.com/team" not in html and "bob" not in html
    assert "Приватных репозиториев: 1" in html and "secret" not in html


def test_journal_window_and_pagination(client, ctx):
    post_event(client, "workflow_run", ci("failure", 1))
    ctx.clock.advance(days=15)
    assert "За последние 14 дней событий пока нет" in client.get("/p/slug1001").text
    assert client.get("/p/slug1001?page=0").status_code == 400
    assert client.get("/p/slug1001?page=abc").status_code == 400
    assert client.get("/p/slug1001?page=99").status_code == 200


def test_badge_svg_and_404s(client, ctx):
    r = client.get("/p/slug1001/badge.svg")
    assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg+xml")
    assert r.headers["cache-control"] == "public, max-age=60" and "❤ 100" in r.text
    assert client.get("/p/nope").status_code == 404
    with ctx.db.tx() as c:
        c.execute("UPDATE chat SET status = 'disabled'")
    assert client.get("/p/slug1001").status_code == 404
    assert client.get("/p/slug1001/badge.svg").status_code == 404


def test_landing_and_healthz(client, ctx):
    health = client.get("/healthz").json()
    assert health == {"status": "ok", "last_webhook_at": None, "last_sim_tick_at": None,
                      "llm_ok": False,
                      "apps": {"main": True, "demo": False}}
    post_event(client, "ping", {"zen": "hi"})
    assert client.get("/healthz").json()["last_webhook_at"] is not None
    page = client.get("/").text
    assert "Тамагочи, который болеет" in page and "/connect" in page


# ---------- подключение, миграция, спячка ----------

def test_migrate_to_supergroup_keeps_everything(client, ctx):
    post_event(client, "workflow_run", ci("failure", 5))
    with ctx.db.tx() as c:
        migrate_chat(c, CHAT, -100999)
    assert ctx.db.one("SELECT COUNT(*) n FROM journal WHERE chat_id = -100999")["n"] == 1
    assert load_pet(ctx.db.conn, -100999).ci_state == "red"
    assert ctx.db.one("SELECT chat_id FROM repo")["chat_id"] == -100999
    assert ctx.db.one("SELECT chat_id FROM installation")["chat_id"] == -100999


def test_old_commit_at_connection_does_not_put_pet_to_sleep(ctx):
    with ctx.db.tx() as c:
        c.execute("UPDATE repo SET last_push_at = ?", ((START - timedelta(days=30)).isoformat(),))
        engine.tick_team(c, CHAT, ctx.clock.now(), ctx.rules)
    assert not load_pet(ctx.db.conn, CHAT).sleeping
    ctx.clock.advance(days=7)
    with ctx.db.tx() as c:
        engine.tick_team(c, CHAT, ctx.clock.now(), ctx.rules)
    assert load_pet(ctx.db.conn, CHAT).sleeping


def test_page_badge_image_uses_absolute_path(client):
    assert 'src="/p/slug1001/badge.svg"' in client.get("/p/slug1001").text


def test_initial_import_does_not_notify_old_overdue_pr(ctx):
    info = {"id": 88, "name": "old", "owner": {"login": "team"}, "private": False, "default_branch": "main"}
    prs = [{"number": 4, "author": "Alice", "draft": False, "created_at": START - timedelta(days=5),
            "reviewed": False, "title": "Старый PR"}]
    with ctx.db.tx() as c:
        engine.add_repo(c, CHAT, 900, info, prs, ctx.clock.now())
        engine.tick_team(c, CHAT, ctx.clock.now(), ctx.rules, notify=False)
    assert ctx.db.one("SELECT COUNT(*) n FROM notification")["n"] == 0
    assert ctx.db.one("SELECT author_login FROM pull_request WHERE number = 4")["author_login"] == "alice"
    ctx.clock.advance(days=1)
    with ctx.db.tx() as c:
        engine.tick_team(c, CHAT, ctx.clock.now(), ctx.rules)
    assert ctx.db.one("SELECT COUNT(*) n FROM notification")["n"] == 0  # обращение по этому PR уже учтено


def test_demo_chat_gets_pr_overdue_after_one_hour(client, ctx):
    with ctx.db.tx() as c:
        c.execute("UPDATE chat SET demo = 1")
    post_event(client, "pull_request", pr_event("opened", created_at=START.isoformat()))
    ctx.clock.advance(hours=1, minutes=1)
    with ctx.db.tx() as c:
        engine.tick_team(c, CHAT, ctx.clock.now(), ctx.demo_rules)
    assert ctx.db.one("SELECT kind FROM notification")["kind"] == "pr_overdue"
    assert ctx.db.one("SELECT COUNT(*) n FROM notification")["n"] == 1
