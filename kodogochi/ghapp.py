"""GitHub App: ключи на диске, JWT RS256, токены установок, манифесты приложений.

Два приложения: main (подключение команд) и demo (персонажи-имитаторы, только демо-репозиторий).
Секреты лежат в DATA_DIR/secrets/<роль>.json с правами 600 и нигде не логируются.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import jwt

from .clock import UTC, utcnow
from .github import GitHub

ROLES = ("main", "demo")
TOKEN_TTL = timedelta(minutes=50)  # токен живёт час, берём с запасом


@dataclass(frozen=True)
class AppCreds:
    role: str
    app_id: int
    slug: str
    pem: str
    webhook_secret: str
    client_id: str | None = None


def secret_path(secrets_dir: Path, role: str) -> Path:
    return secrets_dir / f"{role}.json"


def load_creds(secrets_dir: Path, role: str) -> AppCreds | None:
    path = secret_path(secrets_dir, role)
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    return AppCreds(role=role, app_id=int(data["id"]), slug=data["slug"], pem=data["pem"],
                    webhook_secret=data["webhook_secret"], client_id=data.get("client_id"))


def save_creds(secrets_dir: Path, role: str, conversion: dict) -> AppCreds:
    """conversion — ответ POST /app-manifests/{code}/conversions."""
    data = {k: conversion[k] for k in ("id", "slug", "pem", "webhook_secret")}
    if conversion.get("client_id"):
        data["client_id"] = conversion["client_id"]
    secrets_dir.mkdir(parents=True, exist_ok=True)
    path = secret_path(secrets_dir, role)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)
    return load_creds(secrets_dir, role)


def make_jwt(creds: AppCreds, now: datetime) -> str:
    claims = {"iat": int(now.timestamp()) - 60, "exp": int(now.timestamp()) + 540, "iss": str(creds.app_id)}
    return jwt.encode(claims, creds.pem, algorithm="RS256")


class GitHubApp:
    def __init__(self, creds: AppCreds, api: GitHub, now=utcnow):
        self.creds, self.api, self._now = creds, api, now
        self._tokens: dict[int, tuple[str, datetime]] = {}

    def jwt(self) -> str:
        return make_jwt(self.creds, self._now())

    async def installation(self, installation_id: int) -> dict:
        """Установка по id; 404, если это не наша установка."""
        return await self.api.get(f"/app/installations/{installation_id}", self.jwt())

    async def installation_token(self, installation_id: int) -> str:
        cached = self._tokens.get(installation_id)
        now = self._now()
        if cached and cached[1] > now:
            return cached[0]
        data = await self.api.post(f"/app/installations/{installation_id}/access_tokens", self.jwt())
        token = data["token"]
        self._tokens[installation_id] = (token, now + TOKEN_TTL)
        return token

    def forget_token(self, installation_id: int) -> None:
        self._tokens.pop(installation_id, None)

    async def repositories(self, installation_id: int) -> list[dict]:
        token = await self.installation_token(installation_id)
        return await self.api.pages("/installation/repositories", token, key="repositories")


def install_link(slug: str) -> str:
    return f"https://github.com/apps/{slug}/installations/new"


def manifest(role: str, public_url: str) -> dict:
    hook = {"url": f"{public_url}/gh/app", "active": role == "main"}
    if role == "main":
        return {
            "name": "Kodogochi", "url": public_url, "public": True, "hook_attributes": hook,
            "redirect_url": f"{public_url}/admin/callback", "setup_url": f"{public_url}/gh/setup",
            "setup_on_update": True,
            "default_permissions": {"actions": "read", "checks": "read", "contents": "read",
                                    "pull_requests": "read", "metadata": "read"},
            "default_events": ["workflow_run", "pull_request", "pull_request_review", "push", "repository"],
        }
    return {
        "name": "Kodogochi Demo Team", "url": public_url, "public": False, "hook_attributes": hook,
        "redirect_url": f"{public_url}/admin/callback",
        "default_permissions": {"contents": "write", "pull_requests": "write", "metadata": "read"},
        "default_events": [],
    }


async def convert_manifest(api: GitHub, code: str) -> dict:
    return await api.post(f"/app-manifests/{code}/conversions")


def installed_at(installation: dict) -> datetime:
    return datetime.fromisoformat(installation["created_at"].replace("Z", "+00:00")).astimezone(UTC)
