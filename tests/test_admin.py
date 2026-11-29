import html
import json
import re
import stat

from kodogochi.admin import _hash
from kodogochi.ghapp import load_creds

from .conftest import ADMIN_KEY, PEM


def forms(page: str) -> list[tuple[str, dict]]:
    out = []
    for action, manifest in re.findall(r'<form method="post" action="([^"]+)">\s*<input type="hidden" name="manifest" value="([^"]*)"', page):
        out.append((html.unescape(action), json.loads(html.unescape(manifest))))
    return out


def conversion(app_id=77, slug="kodogochi-demo-team"):
    return {"id": app_id, "slug": slug, "pem": PEM, "webhook_secret": "demo-webhook-secret", "client_id": "Iv1.demo",
            "client_secret": "never-stored"}


def login(client, key=ADMIN_KEY):
    return client.post("/admin/login", data={"key": key}, follow_redirects=False)


def admin_page(client):
    assert login(client).status_code == 303
    return client.get("/admin")


def test_admin_shows_only_login_form_without_session(client, ctx):
    r = client.get("/admin")
    assert r.status_code == 200 and 'action="/admin/login"' in r.text and "Создать приложение" not in r.text
    assert client.get(f"/admin?key={ADMIN_KEY}").text == r.text  # ключ в адресе ничего не открывает
    assert login(client, "wrong").status_code == 401
    ctx.settings = ctx.settings.__class__(**{**ctx.settings.__dict__, "admin_key": None})
    assert client.get("/admin").status_code == 404 and login(client).status_code == 404


def test_login_sets_http_only_secure_cookie_and_stores_only_hash(client, ctx):
    r = login(client)
    cookie = r.headers["set-cookie"]
    assert "HttpOnly" in cookie and "Secure" in cookie and "SameSite=lax" in cookie and "Path=/admin" in cookie
    token = client.cookies.get("kodogochi_admin")
    assert token and ctx.db.one("SELECT 1 FROM admin_session WHERE token_hash = ?", token) is None
    assert ctx.db.one("SELECT COUNT(*) n FROM admin_session")["n"] == 1


def test_session_expires(client, ctx):
    admin_page(client)
    ctx.clock.advance(minutes=61)
    assert "Создать приложение" not in client.get("/admin").text and 'action="/admin/login"' in client.get("/admin").text


def test_login_is_rate_limited_per_ip(client, ctx):
    for _ in range(5):
        assert login(client, "wrong").status_code == 401
    assert login(client, ADMIN_KEY).status_code == 429
    ctx.clock.advance(minutes=11)
    assert login(client, ADMIN_KEY).status_code == 303


def test_short_admin_key_is_rejected_at_startup():
    import pytest
    from kodogochi.settings import load_settings
    with pytest.raises(ValueError, match="ADMIN_KEY"):
        load_settings({"ADMIN_KEY": "short"})


def test_admin_page_offers_missing_apps_with_manifests(client, ctx):
    ctx.apps.clear()
    r = admin_page(client)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    found = forms(r.text)
    assert len(found) == 2 and "Создать приложение Кодогочи" in r.text and "Создать приложение демо-команды" in r.text
    (main_action, main_manifest), (demo_action, demo_manifest) = found
    assert main_action.startswith("https://github.com/settings/apps/new?state=")
    assert main_manifest["name"] == "Kodogochi" and demo_manifest["name"] == "Kodogochi Demo Team"
    assert main_manifest["hook_attributes"]["url"] == "https://pet.test/gh/app"
    assert main_action != demo_action


def test_admin_page_does_not_offer_existing_app(client, ctx):
    r = admin_page(client)
    assert [m["name"] for _, m in forms(r.text)] == ["Kodogochi Demo Team"]
    assert "уже создано" in r.text and "kodogochi" in r.text


def test_callback_converts_manifest_and_stores_secrets_privately(client, ctx, gh):
    ctx.apps.clear()
    (main_action, _), (demo_action, _) = forms(admin_page(client).text)
    state = demo_action.split("state=")[1]
    gh.conversions["abc123"] = conversion()
    r = client.get("/admin/callback", params={"code": "abc123", "state": state})
    assert r.status_code == 200 and "Готово" in r.text
    assert "https://github.com/apps/kodogochi-demo-team/installations/new" in r.text and "kodogochi-demo" in r.text
    for secret in ("demo-webhook-secret", "never-stored", "BEGIN PRIVATE KEY"):
        assert secret not in r.text
    path = ctx.settings.secrets_dir / "demo.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    saved = json.loads(path.read_text())
    assert saved["id"] == 77 and saved["webhook_secret"] == "demo-webhook-secret" and "client_secret" not in saved
    assert load_creds(ctx.settings.secrets_dir, "demo").slug == "kodogochi-demo-team"
    assert "demo" in ctx.apps and client.get("/healthz").json()["apps"] == {"main": True, "demo": True}


def test_callback_needs_admin_session(client, ctx, gh):
    ctx.apps.clear()
    (main_action, _), _ = forms(admin_page(client).text)
    client.cookies.clear()
    gh.calls.clear()
    r = client.get("/admin/callback", params={"code": "c1", "state": main_action.split("state=")[1]})
    assert r.status_code == 400 and gh.calls == []


def test_stale_state_cannot_overwrite_existing_app(client, ctx, gh):
    ctx.apps.clear()
    (main_action, _), _ = forms(admin_page(client).text)
    stale = main_action.split("state=")[1]
    (fresh_action, _), _ = forms(client.get("/admin").text)  # вторая вкладка: старый state погашен
    assert client.get("/admin/callback", params={"code": "c1", "state": stale}).status_code == 400
    gh.conversions["c1"] = conversion(1, "kodogochi")
    assert client.get("/admin/callback", params={"code": "c1", "state": fresh_action.split("state=")[1]}).status_code == 200
    before = (ctx.settings.secrets_dir / "main.json").read_text()
    gh.calls.clear()
    assert ctx.db.one("SELECT COUNT(*) n FROM manifest_state WHERE role = 'main'")["n"] == 0
    with ctx.db.tx() as c:  # state, выданный до создания приложения и пережививший его
        c.execute("INSERT INTO manifest_state (token_hash, role, expires_at) VALUES (?, 'main', '2099-01-01T00:00:00Z')",
                  (_hash("late"),))
    r = client.get("/admin/callback", params={"code": "c2", "state": "late"})
    assert r.status_code == 400 and "уже создано" in r.text and gh.calls == []
    assert (ctx.settings.secrets_dir / "main.json").read_text() == before


def test_callback_state_is_one_time_and_checked_before_github(client, ctx, gh):
    ctx.apps.clear()
    (main_action, _), _ = forms(admin_page(client).text)
    state = main_action.split("state=")[1]
    gh.conversions["c1"] = conversion(1, "kodogochi")
    assert client.get("/admin/callback", params={"code": "c1", "state": state}).status_code == 200
    gh.calls.clear()
    assert client.get("/admin/callback", params={"code": "c1", "state": state}).status_code == 400
    assert client.get("/admin/callback", params={"code": "c1", "state": "forged"}).status_code == 400
    assert client.get("/admin/callback", params={"code": "c1"}).status_code == 400
    assert gh.calls == []  # без валидного state на GitHub не ходим


def test_callback_rejects_expired_state_and_odd_codes(client, ctx, gh):
    ctx.apps.clear()
    (main_action, _), _ = forms(admin_page(client).text)
    state = main_action.split("state=")[1]
    assert client.get("/admin/callback", params={"code": "../x", "state": state}).status_code == 400
    (main_action, _), _ = forms(admin_page(client).text)
    ctx.clock.advance(minutes=61)
    assert client.get("/admin/callback", params={"code": "ok", "state": main_action.split("state=")[1]}).status_code == 400


def test_callback_reports_github_failure_without_saving(client, ctx, gh):
    ctx.apps.clear()
    (ctx.settings.secrets_dir / "main.json").unlink()
    (main_action, _), _ = forms(admin_page(client).text)
    r = client.get("/admin/callback", params={"code": "unknown", "state": main_action.split("state=")[1]})
    assert r.status_code == 502 and "попробуйте ещё раз" in r.text
    assert not (ctx.settings.secrets_dir / "main.json").exists() and "main" not in ctx.apps
