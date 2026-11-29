"""Сквозной прогон: установка App, подключение чата, падение, разбор, починка, страницы."""
import re
from dataclasses import replace

from .conftest import ci, post_event, repo_info, sha
from .support import FakeClaude, claude_script, commit_json, register_failure
from .test_incidents import good_commit_for_fix, settle
from .test_install import NEW_CHAT, NEW_INST, NEW_REPO, connect, fresh_installation, setup, state_from


def test_whole_story_from_install_to_resolved_incident(client, ctx, gh):
    ctx.analyst.client = FakeClaude(claude_script())
    ctx.settings = replace(ctx.settings, demo_group_url="https://t.me/+demo")
    landing = client.get("/").text
    assert "https://t.me/+demo" in landing and "/connect" in landing

    post_event(client, "installation", {"action": "created", "installation": {"id": NEW_INST, "account": {"login": "team"}}})
    token = state_from(connect(ctx))
    fresh_installation(gh, repos=[repo_info(NEW_REPO, name="project")])
    assert "Готово" in setup(client, state=token).text
    slug = ctx.db.one("SELECT public_slug FROM chat WHERE chat_id = ?", NEW_CHAT)["public_slug"]
    assert "Открытых инцидентов нет" in client.get(f"/p/{slug}").text

    def run(conclusion, n, **kw):
        payload = ci(conclusion, n, repo_id=NEW_REPO, **kw)
        payload["installation"]["id"] = NEW_INST
        return post_event(client, "workflow_run", payload)

    run("success", 1)
    register_failure(gh, 2, base=sha(1), commits=[commit_json(2)])
    run("failure", 2)
    settle(ctx)
    (message,) = [m for m in ctx.bot.posted.values() if m["photo"]]
    assert [a for _, _, _, a in ctx.bot.history if a] == ["thinking", "sick"]
    assert "Уверенность: высокая" in message["caption"]
    page = client.get(f"/p/{slug}").text
    assert "получает 100 вместо 90" in page and "pricing.py:42" in page and "/static/pet/web/sick.webp" in page

    ctx.clock.advance(minutes=25)
    good_commit_for_fix(gh)
    run("success", 3, head_sha=sha(3), author="bob")
    settle(ctx)
    assert "выздоровел" in message["caption"] and message["avatar"] == "proud"
    page = client.get(f"/p/{slug}").text
    assert "Починил: bob" in page and "Простой: 25 мин" in page and "Открытых инцидентов нет" in page
    assert re.search(r"<b>bob</b> · починок: 1", page)
    assert client.get(f"/p/{slug}/badge.svg").status_code == 200
    health = client.get("/healthz").json()
    assert health["apps"]["main"] and health["last_webhook_at"]
