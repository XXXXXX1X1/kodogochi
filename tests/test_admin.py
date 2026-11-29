import html
import json
import re
import stat

from kodogochi.ghapp import load_creds

from .conftest import PEM


def forms(page: str) -> list[tuple[str, dict]]:
    out = []
    for action, manifest in re.findall(r'<form method="post" action="([^"]+)">\s*<input type="hidden" name="manifest" value="([^"]*)"', page):
        out.append((html.unescape(action), json.loads(html.unescape(manifest))))
    return out


def conversion(app_id=77, slug="kodogochi-demo-team"):
    return {"id": app_id, "slug": slug, "pem": PEM, "webhook_secret": "demo-webhook-secret", "client_id": "Iv1.demo",
            "client_secret": "never-stored"}


def test_admin_hidden_without_correct_key(client, ctx):
    assert client.get("/admin").status_code == 404
    assert client.get("/admin?key=wrong").status_code == 404
    ctx.settings = ctx.settings.__class__(**{**ctx.settings.__dict__, "admin_key": None})
    assert client.get("/admin?key=").status_code == 404


def test_admin_page_offers_missing_apps_with_manifests(client, ctx):
    ctx.apps.clear()
    r = client.get("/admin?key=adm-key")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    found = forms(r.text)
    assert len(found) == 2 and "Создать приложение Кодогочи" in r.text and "Создать приложение демо-команды" in r.text
    (main_action, main_manifest), (demo_action, demo_manifest) = found
    assert main_action.startswith("https://github.com/settings/apps/new?state=")
    assert main_manifest["name"] == "Kodogochi" and demo_manifest["name"] == "Kodogochi Demo Team"
    assert main_manifest["hook_attributes"]["url"] == "https://pet.test/gh/app"
    assert main_action != demo_action


def test_admin_page_does_not_offer_existing_app(client, ctx):
    r = client.get("/admin?key=adm-key")
    assert [m["name"] for _, m in forms(r.text)] == ["Kodogochi Demo Team"]
    assert "уже создано" in r.text and "kodogochi" in r.text


def test_callback_converts_manifest_and_stores_secrets_privately(client, ctx, gh):
    ctx.apps.clear()
    (main_action, _), (demo_action, _) = forms(client.get("/admin?key=adm-key").text)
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


def test_callback_state_is_one_time_and_checked_before_github(client, ctx, gh):
    ctx.apps.clear()
    (main_action, _), _ = forms(client.get("/admin?key=adm-key").text)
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
    (main_action, _), _ = forms(client.get("/admin?key=adm-key").text)
    state = main_action.split("state=")[1]
    assert client.get("/admin/callback", params={"code": "../x", "state": state}).status_code == 400
    (main_action, _), _ = forms(client.get("/admin?key=adm-key").text)
    ctx.clock.advance(minutes=61)
    assert client.get("/admin/callback", params={"code": "ok", "state": main_action.split("state=")[1]}).status_code == 400


def test_callback_reports_github_failure_without_saving(client, ctx, gh):
    ctx.apps.clear()
    (ctx.settings.secrets_dir / "main.json").unlink()
    (main_action, _), _ = forms(client.get("/admin?key=adm-key").text)
    r = client.get("/admin/callback", params={"code": "unknown", "state": main_action.split("state=")[1]})
    assert r.status_code == 502 and "попробуйте ещё раз" in r.text
    assert not (ctx.settings.secrets_dir / "main.json").exists() and "main" not in ctx.apps
