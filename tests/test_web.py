import json
from dataclasses import replace
from datetime import timedelta

import pytest

from kodogochi import engine
from kodogochi.clock import iso
from kodogochi.db import load_pet
from kodogochi.db import migrate_chat
from kodogochi.settings import load_settings

from .conftest import CHAT, START, ci, make_chat, post_event, pr_event, review, sha


# ---------- страница и бейдж ----------

def test_page_shows_state_journal_and_only_opted_in_fixers(client, ctx):
    with ctx.db.tx() as c:
        c.execute("INSERT INTO member VALUES (?, 1, 'bob', 'Боб', 1)", (CHAT,))
        c.execute("INSERT INTO member VALUES (?, 2, 'carol', 'Кэрол', 0)", (CHAT,))
    post_event(client, "workflow_run", ci("failure", 1))
    post_event(client, "workflow_run", ci("success", 2, author="bob", head_sha=sha(2)))
    post_event(client, "workflow_run", ci("failure", 3))
    post_event(client, "workflow_run", ci("success", 4, author="carol", head_sha=sha(4)))
    post_event(client, "pull_request", pr_event("opened"))
    post_event(client, "pull_request_review", review(reviewer="bob"))
    html = client.get("/p/slug1001").text
    assert "Бублик" in html and "Сборка не прошла" in html and "PR #7 получил ревью" in html
    assert "Боб" in html and "Кэрол" not in html and "участник команды" in html
    assert "/static/pet/web/happy.webp" in html


def test_page_incident_cards_open_and_resolved(client, ctx):
    post_event(client, "workflow_run", ci("failure", 1, head_sha=sha(1)))
    row = ctx.db.one("SELECT id FROM incident")
    analysis = {"headline": "Тест считает скидку неверно", "where": "pricing.py:42", "why": "Убрали вычитание"}
    with ctx.db.tx() as c:
        c.execute("UPDATE incident SET analysis = ?, failed_step = 'Run tests', culprit_sha = ?, culprit_author = 'alice',"
                  " culprit_subject = 'refactor: цена' WHERE id = ?", (json.dumps(analysis), sha(1), row["id"]))
    ctx.clock.advance(minutes=40)
    html = client.get("/p/slug1001").text
    assert "Тест считает скидку неверно" in html and "pricing.py:42" in html and "шаг «Run tests»" in html
    assert "refactor: цена" in html and "alice" in html and "идёт, 40 мин" in html
    assert "/static/pet/web/sick.webp" in html and "Открытых инцидентов нет" not in html
    post_event(client, "workflow_run", ci("success", 2, author="bob", head_sha=sha(2)))
    html = client.get("/p/slug1001").text
    assert "Починил: bob" in html and "Простой: 40 мин" in html and "починено" in html
    assert "Открытых инцидентов нет" in html


def test_page_rerun_is_not_credited_to_anyone(client):
    post_event(client, "workflow_run", ci("failure", 1, head_sha=sha(1)))
    post_event(client, "workflow_run", ci("success", 1, attempt=2, head_sha=sha(1), author="bob"))
    html = client.get("/p/slug1001").text
    assert "Перезапуск сборки помог" in html and "Пока никто не чинил" in html and "Починил:" not in html


def test_page_lists_open_prs_without_review(client, ctx):
    post_event(client, "pull_request", pr_event("opened", number=7))
    ctx.clock.advance(hours=5)
    html = client.get("/p/slug1001").text
    assert "PR ждут ревью" in html and "/pull/7" in html and "ждёт 5 ч" in html
    post_event(client, "pull_request_review", review(number=7))
    assert "PR ждут ревью" not in client.get("/p/slug1001").text


def test_private_repo_cards_hide_everything_but_timing(client, ctx):
    make_chat(ctx, chat_id=-2002, installation_id=901, repo_id=77, private=True, name="secret")
    with ctx.db.tx() as c:
        c.execute("INSERT INTO incident (chat_id, repo_id, workflow_id, workflow_name, branch, status, opened_at,"
                  " run_id, run_number, run_attempt, head_sha, analysis, failed_step, culprit_sha, culprit_author,"
                  " fix_author) VALUES (-2002, 77, 1, 'Секретный CI', 'main', 'open', ?, 1, 1, 1, ?, ?, 'Deploy',"
                  " ?, 'dave', 'erin')",
                  (ctx.clock.now().isoformat(), sha(1), json.dumps({"headline": "Утечка ключа в config.py"}), sha(1)))
        c.execute("INSERT INTO pull_request (repo_id, number, chat_id, author_login, title, opened_at, updated_at, state)"
                  " VALUES (77, 5, -2002, 'frank', 'Секретная фича', ?, ?, 'open')",
                  (ctx.clock.now().isoformat(),) * 2)
    html = client.get("/p/slug2002").text
    assert "Сборка упала в приватном репозитории" in html and "В приватных репозиториях: 1" in html
    for leak in ("config.py", "Секретный CI", "Deploy", "dave", "erin", "frank", "Секретная фича", sha(1)[:7]):
        assert leak not in html


def test_landing_has_gallery_and_optional_demo_link(client, ctx):
    page = client.get("/").text
    assert "/static/pet/web/panic.webp" in page and "Посмотреть живую демо-группу" not in page
    ctx.settings = replace(ctx.settings, demo_group_url="https://t.me/+demo")
    page = client.get("/").text
    assert 'href="https://t.me/+demo"' in page


def demo_incident(ctx, chat_id, *, status, opened_min_ago, resolved_min_ago=None, fix_author=None):
    now = ctx.clock.now()
    analysis = json.dumps({"headline": "упал тест test_total", "where": "shop/cart.py:41"})
    with ctx.db.tx() as c:
        c.execute("INSERT INTO incident (chat_id, repo_id, workflow_id, workflow_name, branch, status, opened_at,"
                  " resolved_at, run_id, run_number, run_attempt, head_sha, analysis, fix_author)"
                  " VALUES (?, 4242, 1, 'CI', 'main', ?, ?, ?, 1, 1, 1, ?, ?, ?)",
                  (chat_id, status, iso(now - timedelta(minutes=opened_min_ago)),
                   iso(now - timedelta(minutes=resolved_min_ago)) if resolved_min_ago is not None else None,
                   sha(1), analysis, fix_author))


def live_card(page: str) -> str:
    return page.split('id="live"', 1)[1].split("</section>", 1)[0]


def test_landing_has_no_live_card_without_demo_chat(client, ctx):
    assert 'id="live"' not in client.get("/").text


def test_landing_live_card_for_sick_demo_pet(client, ctx):
    make_chat(ctx, chat_id=-7007, installation_id=71, repo_id=4242, name="kodogochi-demo", demo=True)
    ctx.settings = replace(ctx.settings, demo_group_url="https://t.me/+demo")
    with ctx.db.tx() as c:
        c.execute("UPDATE pet SET health = 60, mood = 90, ci_state = 'red', red_since = ? WHERE chat_id = -7007",
                  (iso(ctx.clock.now() - timedelta(minutes=30)),))
    demo_incident(ctx, -7007, status="open", opened_min_ago=30)
    card = live_card(client.get("/").text)
    assert "Сейчас в демо-группе: Бублик" in card and "/static/pet/web/sick.webp" in card
    assert "болеет: упал тест test_total в shop/cart.py:41, 30 мин" in card
    assert "60/100" in card and "90/100" in card and "width:60%" in card
    assert 'href="https://t.me/+demo"' in card and "Вступить в демо-группу" in card
    assert 'href="/p/slug7007"' in card and "Страница питомца" in card


def test_landing_live_card_green_with_last_fix_and_without_join_button(client, ctx):
    make_chat(ctx, chat_id=-7007, installation_id=71, repo_id=4242, name="kodogochi-demo", demo=True)
    demo_incident(ctx, -7007, status="resolved", opened_min_ago=40, resolved_min_ago=12, fix_author="petya")
    card = live_card(client.get("/").text)
    assert "всё зелёное, починили 12 мин назад" in card and "/static/pet/web/happy.webp" in card
    assert "Вступить" not in card and "100/100" in card


def test_landing_live_card_ignores_inactive_and_regular_chats(client, ctx):
    make_chat(ctx, chat_id=-7007, installation_id=71, repo_id=4242, name="kodogochi-demo", demo=True, status="disabled")
    assert 'id="live"' not in client.get("/").text


def test_landing_live_card_shows_dead_pet(client, ctx):
    make_chat(ctx, chat_id=-7007, installation_id=71, repo_id=4242, name="kodogochi-demo", demo=True)
    with ctx.db.tx() as c:
        c.execute("UPDATE pet SET health = 0, dead = 1, ci_state = 'red' WHERE chat_id = -7007")
    demo_incident(ctx, -7007, status="open", opened_min_ago=55)
    card = live_card(client.get("/").text)
    assert "умер: упал тест test_total" in card and "/static/pet/web/dead.webp" in card


def test_static_pictures_are_served(client):
    for name in ("happy", "dead", "thinking"):
        r = client.get(f"/static/pet/web/{name}.webp")
        assert r.status_code == 200 and r.headers["content-type"] == "image/webp"


def test_demo_group_url_must_be_https():
    with pytest.raises(ValueError, match="DEMO_GROUP_URL"):
        load_settings({"DEMO_GROUP_URL": "javascript:alert(1)"})
    assert load_settings({}).demo_group_url is None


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
                      "llm_ok": False, "llm_backend": "none",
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
