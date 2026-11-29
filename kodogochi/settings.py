"""Настройки из переменных окружения и config/rules.toml."""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .rules import Rules

ROOT = Path(__file__).resolve().parent.parent


def _read_secret_file(path: str) -> str | None:
    if not path:
        return None
    text = Path(path).read_text(encoding="utf-8").strip()
    return text or None


def _https_url(value: str, name: str) -> str | None:
    if not value:
        return None
    if not value.startswith("https://"):
        raise ValueError(f"{name} должен начинаться с https://")
    return value


@dataclass(frozen=True)
class Settings:
    bot_token: str | None
    public_url: str
    data_dir: Path
    db_path: Path
    backup_dir: Path
    default_tz: str
    admin_key: str | None
    anthropic_key: str | None
    claude_bin: str
    claude_token_file: Path | None
    llm_model: str
    llm_daily_usd: float
    tick_seconds: float
    notify_seconds: float
    sim_seconds: float
    demo_group_url: str | None
    config_dir: Path

    @property
    def static_dir(self) -> Path:
        return ROOT / "kodogochi" / "static"

    @property
    def secrets_dir(self) -> Path:
        return self.data_dir / "secrets"

    def _rules_data(self) -> dict:
        return tomllib.loads((self.config_dir / "rules.toml").read_text(encoding="utf-8"))

    def rules(self) -> Rules:
        return Rules(**self._rules_data()["rules"])

    def demo_rules(self) -> Rules:
        data = self._rules_data()
        return Rules(**{**data["rules"], **data["demo"]})


MIN_ADMIN_KEY = 32


def load_settings(env: dict[str, str] | None = None) -> Settings:
    env = dict(os.environ if env is None else env)
    if env.get("ADMIN_KEY") and len(env["ADMIN_KEY"]) < MIN_ADMIN_KEY:
        raise ValueError(f"ADMIN_KEY короче {MIN_ADMIN_KEY} символов")
    data_dir = Path(env.get("DATA_DIR", str(ROOT / "data")))
    return Settings(
        bot_token=env.get("BOT_TOKEN") or None,
        public_url=env.get("PUBLIC_URL", "http://localhost:8000").rstrip("/"),
        data_dir=data_dir,
        db_path=Path(env.get("DB_PATH", str(data_dir / "kodogochi-v2.db"))),
        backup_dir=Path(env.get("BACKUP_DIR", str(data_dir / "backups"))),
        default_tz=env.get("DEFAULT_TZ", "Asia/Novosibirsk"),
        admin_key=env.get("ADMIN_KEY") or None,
        anthropic_key=_read_secret_file(env.get("ANTHROPIC_KEY_FILE", "")),
        claude_bin=env.get("CLAUDE_BIN", "/usr/local/bin/claude"),
        claude_token_file=Path(env["CLAUDE_OAUTH_TOKEN_FILE"]) if env.get("CLAUDE_OAUTH_TOKEN_FILE") else None,
        llm_model=env.get("LLM_MODEL", "claude-opus-5-5"),
        llm_daily_usd=float(env.get("LLM_DAILY_USD", "10")),
        tick_seconds=float(env.get("TICK_SECONDS", "60")),
        notify_seconds=float(env.get("NOTIFY_SECONDS", "20")),
        sim_seconds=float(env.get("SIM_SECONDS", "600")),
        demo_group_url=_https_url(env.get("DEMO_GROUP_URL", ""), "DEMO_GROUP_URL"),
        config_dir=Path(env.get("CONFIG_DIR", str(ROOT / "config"))),
    )
