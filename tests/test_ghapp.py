import asyncio
import json
import stat
from datetime import timedelta

import httpx
import jwt
import pytest

from kodogochi.ghapp import GitHubApp, load_creds, make_jwt, manifest, save_creds
from kodogochi.github import GitHub, GitHubError, RateLimited

from .conftest import INSTALLATION, PEM, PUB, START, repo_info


def test_jwt_is_rs256_with_backdated_iat_and_short_exp(ctx):
    creds = ctx.main_app.creds
    token = make_jwt(creds, START)
    assert jwt.get_unverified_header(token)["alg"] == "RS256"
    claims = jwt.decode(token, PUB, algorithms=["RS256"], options={"verify_exp": False, "verify_iat": False})
    assert claims == {"iat": int(START.timestamp()) - 60, "exp": int(START.timestamp()) + 540, "iss": "1234"}


def test_installation_token_is_cached_for_fifty_minutes(ctx, gh):
    app = ctx.main_app
    first = asyncio.run(app.installation_token(INSTALLATION))
    assert asyncio.run(app.installation_token(INSTALLATION)) == first
    assert gh.tokens_issued == 1
    ctx.clock.advance(minutes=49)
    assert asyncio.run(app.installation_token(INSTALLATION)) == first
    ctx.clock.advance(minutes=2)
    assert asyncio.run(app.installation_token(INSTALLATION)) != first
    assert gh.tokens_issued == 2


def test_repositories_are_paginated(ctx, gh):
    gh.add_installation(INSTALLATION, repos=[repo_info(i, name=f"r{i}") for i in range(1, 121)])
    repos = asyncio.run(ctx.main_app.repositories(INSTALLATION))
    assert [r["id"] for r in repos] == list(range(1, 121))


def test_creds_file_is_private_and_roundtrips(tmp_path):
    creds = save_creds(tmp_path / "secrets", "demo", {"id": 5, "slug": "demo-app", "pem": PEM,
                                                      "webhook_secret": "w", "client_id": "c", "extra": "dropped"})
    path = tmp_path / "secrets" / "demo.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert load_creds(tmp_path / "secrets", "demo") == creds and creds.client_id == "c"
    assert "extra" not in json.loads(path.read_text())
    assert load_creds(tmp_path / "secrets", "main") is None


def test_manifests_match_the_spec():
    main = manifest("main", "https://pet.test")
    assert main["public"] is True and main["setup_on_update"] is True
    assert main["hook_attributes"] == {"url": "https://pet.test/gh/app", "active": True}
    assert main["redirect_url"] == "https://pet.test/admin/callback" and main["setup_url"] == "https://pet.test/gh/setup"
    assert main["default_permissions"] == {"actions": "read", "checks": "read", "contents": "read",
                                           "pull_requests": "read", "metadata": "read"}
    assert main["default_events"] == ["workflow_run", "pull_request", "pull_request_review", "push", "repository"]
    demo = manifest("demo", "https://pet.test")
    assert demo["public"] is False and demo["hook_attributes"]["active"] is False
    assert demo["default_permissions"] == {"contents": "write", "pull_requests": "write", "metadata": "read"}
    assert "setup_url" not in demo


def test_rate_limit_and_errors_are_typed():
    def handler(request):
        if request.url.path == "/limited":
            return httpx.Response(403, headers={"x-ratelimit-remaining": "0", "retry-after": "30"}, json={})
        return httpx.Response(404, json={"message": "Not Found"})

    api = GitHub(transport=httpx.MockTransport(handler))
    with pytest.raises(RateLimited) as limited:
        asyncio.run(api.get("/limited"))
    assert limited.value.retry_after == 30
    with pytest.raises(GitHubError) as missing:
        asyncio.run(api.get("/nope"))
    assert missing.value.status == 404
    assert api.rate_remaining == 0


def test_github_app_uses_injected_clock_for_jwt(ctx):
    app = GitHubApp(ctx.main_app.creds, ctx.api, lambda: START + timedelta(days=1))
    claims = jwt.decode(app.jwt(), PUB, algorithms=["RS256"], options={"verify_exp": False, "verify_iat": False})
    assert claims["iat"] == int((START + timedelta(days=1)).timestamp()) - 60
