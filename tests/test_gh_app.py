
from kodogochi.db import load_pet

from .conftest import CHAT, REPO_ID, ci, make_chat, post_event, pr_event, push, review


def notifications(ctx):
    return [r["kind"] for r in ctx.db.all("SELECT kind FROM notification WHERE chat_id = ? ORDER BY id", CHAT)]


def test_signed_push_accepted_and_duplicate_ignored(client, ctx):
    r = post_event(client, "push", push(), delivery="same")
    assert r.status_code == 202 and r.json() == {"status": "accepted"}
    r = post_event(client, "push", push(), delivery="same")
    assert r.status_code == 200 and r.json() == {"status": "duplicate"}
    assert ctx.db.one("SELECT COUNT(*) n FROM event WHERE origin = 'webhook'")["n"] == 1
    assert ctx.db.meta("last_webhook_at") is not None


def test_bad_signature_401_and_nothing_stored(client, ctx):
    r = post_event(client, "push", push(), secret="wrong")
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "bad_signature" and r.json()["error"]["request_id"].startswith("req-")
    assert ctx.db.one("SELECT COUNT(*) n FROM delivery")["n"] == 0


def test_non_ascii_signature_is_401_not_500(client):
    body = b"{}"
    r = client.post("/gh/app", content=body, headers={
        "X-GitHub-Event": "push", "X-GitHub-Delivery": "d-x",
        "X-Hub-Signature-256": "sha256=\xe9".encode("latin-1")})
    assert r.status_code == 401


def test_app_without_credentials_503(client, ctx):
    ctx.apps.clear()
    assert post_event(client, "push", push()).status_code == 503


def test_push_without_repository_id_422(client):
    payload = push()
    del payload["repository"]["id"]
    assert post_event(client, "push", payload).status_code == 422


def test_unknown_repository_and_foreign_installation_are_ignored(client, ctx):
    assert post_event(client, "push", push(repo_id=99)).json() == {"status": "ignored"}
    payload = push()
    payload["installation"]["id"] = 12345  # репозиторий известен, но установка другая
    assert post_event(client, "push", payload).json() == {"status": "ignored"}
    assert ctx.db.one("SELECT COUNT(*) n FROM event")["n"] == 0


def test_invalid_json_and_missing_headers_400(client):
    assert post_event(client, "push", None, raw=b"{not json").status_code == 400
    r = client.post("/gh/app", content=b"{}")
    assert r.status_code == 400 and r.json()["error"]["code"] == "missing_headers"


def test_too_large_413(client):
    assert post_event(client, "push", None, raw=b"x" * (2 * 1024 * 1024 + 1)).status_code == 413


def test_ping_and_unsupported_events(client):
    assert post_event(client, "ping", {"zen": "hi"}).json() == {"status": "pong"}
    r = post_event(client, "issues", {"action": "opened", "repository": {"id": 42}})
    assert r.status_code == 200 and r.json() == {"status": "ignored"}
    r = post_event(client, "workflow_run", {**ci("failure", 1), "action": "requested"})
    assert r.json() == {"status": "ignored"}


def test_bad_sha_422(client):
    assert post_event(client, "push", push(after="zzz")).status_code == 422


def test_ci_flow_through_webhook(client, ctx):
    assert post_event(client, "workflow_run", ci("failure", 5, actor="Bob")).status_code == 202
    pet = load_pet(ctx.db.conn, CHAT)
    assert pet.ci_state == "red" and pet.red_actor == "bob"
    assert ctx.db.one("SELECT status FROM incident")["status"] == "open"
    # другая ветка и запуски для PR не трогают состояние
    post_event(client, "workflow_run", ci("success", 6, branch="feature"))
    post_event(client, "workflow_run", ci("success", 7, run_event="pull_request"))
    assert load_pet(ctx.db.conn, CHAT).ci_state == "red"
    post_event(client, "workflow_run", ci("success", 8, actor="carol"))
    assert load_pet(ctx.db.conn, CHAT).ci_state == "green"
    assert notifications(ctx) == []  # о сборке пишет инцидент, а не очередь уведомлений
    assert ctx.db.one("SELECT status FROM incident")["status"] == "resolved"
    labels = [r["safe_label"] for r in ctx.db.all("SELECT safe_label FROM journal ORDER BY id")]
    assert labels == ["Сборка не прошла", "Сборка снова зелёная"]


def test_all_workflows_are_watched_and_pet_heals_after_last_green(client, ctx):
    post_event(client, "workflow_run", ci("failure", 1, workflow_id=1))
    post_event(client, "workflow_run", ci("failure", 1, workflow_id=2))
    assert ctx.db.one("SELECT COUNT(*) n FROM ci_flow WHERE state = 'red'")["n"] == 2
    post_event(client, "workflow_run", ci("success", 2, workflow_id=1))
    assert load_pet(ctx.db.conn, CHAT).ci_state == "red"
    post_event(client, "workflow_run", ci("success", 2, workflow_id=2))
    assert load_pet(ctx.db.conn, CHAT).ci_state == "green"
    assert [r["status"] for r in ctx.db.all("SELECT status FROM incident ORDER BY id")] == ["resolved", "resolved"]


def test_old_run_does_not_roll_back_state(client, ctx):
    post_event(client, "workflow_run", ci("failure", 10))
    post_event(client, "workflow_run", ci("success", 9))
    assert load_pet(ctx.db.conn, CHAT).ci_state == "red"
    post_event(client, "workflow_run", ci("success", 10, attempt=2))  # перезапуск того же запуска
    assert load_pet(ctx.db.conn, CHAT).ci_state == "green"


def test_pr_and_review_flow(client, ctx):
    post_event(client, "pull_request", pr_event("opened"))
    row = ctx.db.one("SELECT * FROM pull_request WHERE number = 7")
    assert row["state"] == "open" and row["eligible_since"] is not None and row["repo_id"] == REPO_ID
    post_event(client, "pull_request_review", review())
    assert ctx.db.one("SELECT credited FROM pull_request WHERE number = 7")["credited"] == 1
    assert ctx.db.one("SELECT helper_login FROM journal WHERE kind = 'pr_reviewed'")["helper_login"] == "bob"
    assert notifications(ctx) == []  # свежий PR: ревью без сообщения в чат


def test_review_of_closed_unmerged_pr_gives_no_credit_or_mood(client, ctx):
    post_event(client, "pull_request", pr_event("opened"))
    post_event(client, "pull_request", pr_event("closed"))
    mood = load_pet(ctx.db.conn, CHAT).mood
    post_event(client, "pull_request_review", review())
    assert ctx.db.one("SELECT credited FROM pull_request WHERE number = 7")["credited"] == 0
    assert load_pet(ctx.db.conn, CHAT).mood == mood
    assert ctx.db.one("SELECT COUNT(*) n FROM journal WHERE kind = 'pr_reviewed'")["n"] == 0


def test_friday_push_via_webhook_uses_chat_timezone(client, ctx):
    # пятница 27.11, 18:30 по Новосибирску = 11:30 UTC
    post_event(client, "push", push(after="f" * 40, pushed_at=1795779000))
    assert notifications(ctx) == ["friday_push"]


def test_late_old_push_does_not_rewind_sleep_timer(client, ctx):
    from .conftest import START
    from datetime import timedelta
    post_event(client, "push", push(after="1" * 40, pushed_at=int(START.timestamp())))
    post_event(client, "push", push(after="2" * 40, pushed_at=int((START - timedelta(days=6)).timestamp())))
    assert ctx.db.one("SELECT last_push_at FROM repo WHERE chat_id = ?", CHAT)["last_push_at"].startswith("2026-11-23")


def test_disabled_chat_ignores_events(client, ctx):
    with ctx.db.tx() as c:
        c.execute("UPDATE chat SET status = 'disabled'")
    assert post_event(client, "push", push()).json() == {"status": "ignored"}


def test_two_chats_events_are_routed_by_repository(client, ctx):
    make_chat(ctx, chat_id=-2002, installation_id=901, repo_id=77, name="other")
    payload = ci("failure", 1, repo_id=77)
    payload["installation"]["id"] = 901
    post_event(client, "workflow_run", payload)
    assert load_pet(ctx.db.conn, -2002).ci_state == "red"
    assert load_pet(ctx.db.conn, CHAT).ci_state == "green"


def test_private_repo_hides_details_in_journal(client, ctx):
    make_chat(ctx, chat_id=-2002, installation_id=901, repo_id=77, private=True, name="secret")
    with ctx.db.tx() as c:
        from kodogochi import engine
        engine.record(c, -2002, [engine.R.Effect("pr_merged", "k", helper="bob",
                                                 facts={"repo_id": 77, "pr_number": 3})], ctx.clock.now())
    assert ctx.db.one("SELECT safe_label FROM journal WHERE chat_id = -2002")["safe_label"] == "PR принят"
