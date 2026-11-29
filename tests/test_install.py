import asyncio
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

from kodogochi import bot as B
from kodogochi.install import consume_state

from .conftest import CHAT, INSTALLATION, START, make_chat, post_event, repo_info

NEW_CHAT, NEW_INST, NEW_REPO = -3003, 901, 77


class Msg:
    def __init__(self, ctx, chat_id=NEW_CHAT, user_id=7):
        self.chat = SimpleNamespace(id=chat_id)
        self.from_user = SimpleNamespace(id=user_id, first_name="Аня")
        self.bot = ctx.bot
        self.replies = []

    async def reply(self, text, **kwargs):
        self.replies.append((text, kwargs))

    answer = reply


def connect(ctx, chat_id=NEW_CHAT, user_id=7):
    msg = Msg(ctx, chat_id, user_id)
    asyncio.run(B.group_connect(msg, ctx))
    return msg


def state_from(msg) -> str:
    url = msg.replies[0][1]["reply_markup"].inline_keyboard[0][0].url
    assert url.startswith("https://github.com/apps/kodogochi/installations/new?state=")
    return parse_qs(urlparse(url).query)["state"][0]


def fresh_installation(gh, installation_id=NEW_INST, repos=None):
    gh.add_installation(installation_id, created_at="2026-11-23T02:50:00Z",
                        repos=repos if repos is not None else [repo_info(NEW_REPO, name="web")])


def setup(client, installation_id=NEW_INST, state=None):
    params = {"installation_id": str(installation_id), "setup_action": "install"}
    if state is not None:
        params["state"] = state
    return client.get("/gh/setup", params=params)


# ---------- /connect ----------

def test_connect_requires_group_admin(ctx):
    msg = connect(ctx, user_id=999)
    assert "только администратор" in msg.replies[0][0]
    assert ctx.db.one("SELECT 1 FROM install_state") is None and ctx.db.one("SELECT 1 FROM chat WHERE chat_id = ?", NEW_CHAT) is None


def test_connect_without_app_says_service_not_configured(ctx):
    ctx.apps.clear()
    assert "ещё не настроен" in connect(ctx).replies[0][0]


def test_connect_gives_one_time_link_and_stores_only_hash(ctx):
    token = state_from(connect(ctx))
    row = ctx.db.one("SELECT * FROM install_state")
    assert row["token_hash"] != token and row["chat_id"] == NEW_CHAT and row["used_at"] is None
    assert ctx.db.one("SELECT status FROM chat WHERE chat_id = ?", NEW_CHAT)["status"] == "active"


# ---------- /gh/setup ----------

def test_setup_with_state_binds_repos_and_writes_to_chat(client, ctx, gh):
    token = state_from(connect(ctx))
    fresh_installation(gh)
    gh.pulls["team/web"] = [{"number": 5, "user": {"login": "Alice"}, "draft": False, "created_at": "2026-11-22T10:00:00Z"},
                            {"number": 6, "user": {"login": "bob"}, "draft": False, "created_at": "2026-11-22T11:00:00Z"}]
    gh.reviews["team/web#6"] = [{"submitted_at": "2026-11-22T12:00:00Z", "user": {"login": "carol"}}]
    r = setup(client, state=token)
    assert r.status_code == 200 and "Готово" in r.text
    assert ctx.db.one("SELECT chat_id FROM installation WHERE installation_id = ?", NEW_INST)["chat_id"] == NEW_CHAT
    assert ctx.db.one("SELECT name, chat_id FROM repo WHERE github_repo_id = ?", NEW_REPO)["chat_id"] == NEW_CHAT
    prs = {p["number"]: p for p in ctx.db.all("SELECT * FROM pull_request WHERE repo_id = ?", NEW_REPO)}
    assert prs[5]["author_login"] == "alice" and prs[5]["credited"] == 0 and prs[6]["credited"] == 1
    assert ctx.bot.messages and ctx.bot.messages[0][0] == NEW_CHAT and "team/web" in ctx.bot.messages[0][1]
    assert ctx.db.one("SELECT COUNT(*) n FROM notification")["n"] == 0  # история подключения молчит
    assert ("GET", f"/app/installations/{NEW_INST}") in gh.calls  # id подтверждён под JWT


def test_setup_state_is_one_time(client, ctx, gh):
    token = state_from(connect(ctx))
    fresh_installation(gh)
    assert setup(client, state=token).status_code == 200
    # тот же state с другой свежей установкой уже не годится: страница выдаёт код вместо привязки
    fresh_installation(gh, 902, repos=[repo_info(78, name="api")])
    r = setup(client, 902, state=token)
    assert "/bind" in r.text
    assert ctx.db.one("SELECT chat_id FROM installation WHERE installation_id = 902")["chat_id"] is None


def test_expired_state_falls_back_to_code(client, ctx, gh):
    token = state_from(connect(ctx))
    ctx.clock.advance(minutes=31)
    gh.installations.clear()
    fresh_installation(gh)
    gh.installations[NEW_INST]["created_at"] = "2026-11-23T03:20:00Z"
    assert consume_state(ctx, token) is None
    r = setup(client, state=token)
    assert r.status_code == 200 and "/bind" in r.text
    assert ctx.db.one("SELECT chat_id FROM installation WHERE installation_id = ?", NEW_INST)["chat_id"] is None


def test_forged_installation_id_is_rejected(client, ctx, gh):
    token = state_from(connect(ctx))
    r = setup(client, 4242, state=token)  # GitHub отвечает 404: такой установки у приложения нет
    assert r.status_code == 400 and "не знает" in r.text
    assert ctx.db.one("SELECT 1 FROM installation WHERE installation_id = 4242") is None
    assert setup(client, "abc", state=token).status_code == 400


def test_foreign_installation_cannot_be_taken_with_own_state(client, ctx, gh):
    gh.add_installation(INSTALLATION, created_at="2026-11-23T02:55:00Z")
    token = state_from(connect(ctx))
    r = setup(client, INSTALLATION, state=token)  # установка уже принадлежит чату CHAT
    assert r.status_code == 200
    assert ctx.db.one("SELECT chat_id FROM installation WHERE installation_id = ?", INSTALLATION)["chat_id"] == CHAT
    assert all(chat != NEW_CHAT for chat, _ in ctx.bot.messages)


def test_old_unbound_installation_is_rejected(client, ctx, gh):
    token = state_from(connect(ctx))
    gh.add_installation(NEW_INST, created_at="2026-11-20T10:00:00Z", repos=[repo_info(NEW_REPO, name="web")])
    r = setup(client, state=token)
    assert r.status_code == 400 and "старше 30 минут" in r.text
    assert ctx.db.one("SELECT 1 FROM repo WHERE github_repo_id = ?", NEW_REPO) is None


def test_setup_survives_github_outage_with_error_page(client, ctx, gh):
    gh.fail_paths["/app/installations"] = 503
    r = setup(client, NEW_INST)
    assert r.status_code == 502 and "не отвечает" in r.text


def test_reconfigure_bound_installation_refreshes_repos(client, ctx, gh):
    token = state_from(connect(ctx))
    fresh_installation(gh)
    setup(client, state=token)
    gh.repos[NEW_INST] = [repo_info(NEW_REPO, name="web"), repo_info(78, name="api")]
    ctx.bot.messages.clear()
    assert setup(client).status_code == 200
    assert ctx.db.one("SELECT COUNT(*) n FROM repo WHERE chat_id = ?", NEW_CHAT)["n"] == 2
    assert "team/api" in ctx.bot.messages[0][1]


def test_repo_followed_by_another_chat_is_skipped(client, ctx, gh):
    token = state_from(connect(ctx))
    fresh_installation(gh, repos=[repo_info(42, name="project"), repo_info(NEW_REPO, name="web")])
    setup(client, state=token)
    assert ctx.db.one("SELECT chat_id FROM repo WHERE github_repo_id = 42")["chat_id"] == CHAT
    assert ctx.db.one("SELECT chat_id FROM repo WHERE github_repo_id = ?", NEW_REPO)["chat_id"] == NEW_CHAT
    assert "Пропустил" in ctx.bot.messages[0][1]


# ---------- /bind ----------

def bind(ctx, code, chat_id=NEW_CHAT, user_id=7):
    ctx_msg = Msg(ctx, chat_id, user_id)
    asyncio.run(B.group_bind(ctx_msg, SimpleNamespace(args=code), ctx))
    return ctx_msg.replies[0][0]


def issue_code(client, ctx, gh):
    fresh_installation(gh)
    page = setup(client).text
    return page.split("/bind ")[1].split("<")[0].strip()


def test_bind_code_roundtrip(client, ctx, gh):
    code = issue_code(client, ctx, gh)
    assert len(code) == 6
    assert "Подключил" in bind(ctx, code)
    assert ctx.db.one("SELECT chat_id FROM installation WHERE installation_id = ?", NEW_INST)["chat_id"] == NEW_CHAT
    assert "Код не подошёл" in bind(ctx, code)  # код одноразовый


def test_bind_code_expires(client, ctx, gh):
    code = issue_code(client, ctx, gh)
    ctx.clock.advance(minutes=31)
    assert "Код не подошёл" in bind(ctx, code)


def test_bind_requires_admin_and_rate_limits_guesses(client, ctx, gh):
    code = issue_code(client, ctx, gh)
    assert "только администратор" in bind(ctx, code, user_id=999)
    for _ in range(5):
        assert "Код не подошёл" in bind(ctx, "000000")
    assert "Слишком много" in bind(ctx, code)
    ctx.clock.advance(minutes=11)
    assert "Подключил" in bind(ctx, code)


def test_bind_refuses_installation_of_another_chat(client, ctx, gh):
    code = issue_code(client, ctx, gh)
    with ctx.db.tx() as c:
        c.execute("INSERT INTO chat (chat_id, owner_tg_id, name, tz, public_slug, status, created_at)"
                  " VALUES (-5, 1, 'x', 'UTC', 'x', 'active', ?)", (START.isoformat(),))
        c.execute("UPDATE installation SET chat_id = -5 WHERE installation_id = ?", (NEW_INST,))
    assert "Код не подошёл" in bind(ctx, code)


# ---------- события установки ----------

def installation_payload(action, installation_id=NEW_INST, **extra):
    return {"action": action, "installation": {"id": installation_id, "account": {"login": "team"}}, **extra}


def bound_chat(client, ctx, gh):
    token = state_from(connect(ctx))
    fresh_installation(gh)
    setup(client, state=token)
    ctx.bot.messages.clear()


def test_installation_created_event_stores_unbound_row(client, ctx):
    assert post_event(client, "installation", installation_payload("created")).status_code == 202
    row = ctx.db.one("SELECT chat_id, account FROM installation WHERE installation_id = ?", NEW_INST)
    assert row["chat_id"] is None and row["account"] == "team"


def test_installation_deleted_removes_repos_and_tells_chat(client, ctx, gh):
    bound_chat(client, ctx, gh)
    post_event(client, "workflow_run", {"action": "completed", "repository": {"id": NEW_REPO},
                                        "installation": {"id": NEW_INST},
                                        "workflow_run": {"workflow_id": 1, "name": "CI", "head_branch": "main",
                                                         "run_number": 1, "run_attempt": 1, "conclusion": "failure",
                                                         "actor": {"login": "bob"}, "event": "push"}})
    assert post_event(client, "installation", installation_payload("deleted")).status_code == 202
    assert ctx.db.one("SELECT 1 FROM repo WHERE github_repo_id = ?", NEW_REPO) is None
    assert ctx.db.one("SELECT 1 FROM installation WHERE installation_id = ?", NEW_INST) is None
    assert ctx.db.one("SELECT ci_state FROM pet WHERE chat_id = ?", NEW_CHAT)["ci_state"] == "green"
    assert "удалили" in ctx.bot.messages[0][1]


def test_installation_suspend_and_unsuspend(client, ctx):
    post_event(client, "installation", installation_payload("created"))
    post_event(client, "installation", installation_payload("suspend"))
    assert ctx.db.one("SELECT suspended FROM installation WHERE installation_id = ?", NEW_INST)["suspended"] == 1
    post_event(client, "installation", installation_payload("unsuspend"))
    assert ctx.db.one("SELECT suspended FROM installation WHERE installation_id = ?", NEW_INST)["suspended"] == 0


def test_installation_repositories_added_and_removed(client, ctx, gh):
    bound_chat(client, ctx, gh)
    gh.repos[NEW_INST] = [repo_info(NEW_REPO, name="web"), repo_info(78, name="api")]
    r = post_event(client, "installation_repositories",
                   installation_payload("added", repositories_added=[{"id": 78}], repositories_removed=[]))
    assert r.status_code == 202 and ctx.db.one("SELECT name FROM repo WHERE github_repo_id = 78")["name"] == "api"
    gh.repos[NEW_INST] = [repo_info(78, name="api")]
    post_event(client, "installation_repositories",
               installation_payload("removed", repositories_added=[], repositories_removed=[{"id": NEW_REPO}]))
    assert ctx.db.one("SELECT 1 FROM repo WHERE github_repo_id = ?", NEW_REPO) is None
    assert "Больше не слежу" in ctx.bot.messages[-1][1]


def test_installation_repositories_for_unbound_installation_ignored(client, ctx):
    post_event(client, "installation", installation_payload("created"))
    r = post_event(client, "installation_repositories", installation_payload("added", repositories_added=[{"id": 1}]))
    assert r.json() == {"status": "ignored"}


def test_github_failure_during_event_returns_502_and_allows_redelivery(client, ctx, gh):
    bound_chat(client, ctx, gh)
    gh.repos[NEW_INST] = [repo_info(NEW_REPO, name="web"), repo_info(78, name="api")]
    gh.fail_paths["/app/installations"] = 503
    ctx.apps["main"]._tokens.clear()
    payload = installation_payload("added", repositories_added=[{"id": 78}])
    assert post_event(client, "installation_repositories", payload, delivery="redo").status_code == 502
    gh.fail_paths.clear()
    assert post_event(client, "installation_repositories", payload, delivery="redo").status_code == 202


def test_pet_card_without_repos_points_to_connect(ctx):
    make_chat(ctx, chat_id=-7, installation_id=905, repo_id=1, bound=False)
    assert "/connect" in B.pet_card(ctx, -7)[0]
    assert "Слежу за: team/project" in B.pet_card(ctx, CHAT)[0]
