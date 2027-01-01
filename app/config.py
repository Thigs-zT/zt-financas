"""Application configuration loaded from environment variables."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

PLUGGY_ITEM_PREFIX = "PLUGGY_ITEM_"


@dataclass(frozen=True)
class Settings:
    """Runtime settings for zT Finanças sync, storage, and Telegram alerts."""

    db_path: Path = Path("./data/financas.db")
    pluggy_client_id: str | None = field(default=None, repr=False)
    pluggy_client_secret: str | None = field(default=None, repr=False)
    pluggy_items: dict[str, str] = field(default_factory=dict)
    pluggy_base_url: str = "https://api.pluggy.ai"
    pluggy_key_expires_at: str | None = None
    wise_api_token: str | None = field(default=None, repr=False)
    wise_base_url: str = "https://api.wise.com"
    http_timeout: float = 30.0
    alerts_enabled: bool = False
    telegram_bot_token: str | None = field(default=None, repr=False)
    telegram_chat_id: str | None = field(default=None, repr=False)
    app_public_url: str | None = None
    alert_high_spend_brl: float = 250.0


def _clean_env(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped if stripped else None


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    cleaned = value.strip().lower()
    if cleaned in ("1", "true", "yes", "on"):
        return True
    if cleaned in ("0", "false", "no", "off"):
        return False
    return default


def _parse_float(value: str | None, default: float) -> float:
    cleaned = _clean_env(value)
    if cleaned is None:
        return default
    try:
        parsed = float(cleaned.replace(",", "."))
        return parsed if parsed > 0 else default
    except ValueError:
        return default


def load_settings(
    env_file: Path | str | None = ".env",
    environ: Mapping[str, str] | None = None,
) -> Settings:
    """Load settings from `.env` (unless explicit `environ` is provided)."""
    if environ is None:
        if env_file is not None:
            load_dotenv(dotenv_path=env_file, override=False)
        env: Mapping[str, str] = os.environ
    else:
        env = environ

    pluggy_items: dict[str, str] = {}
    for key in sorted(env.keys()):
        if not key.startswith(PLUGGY_ITEM_PREFIX):
            continue
        label = key[len(PLUGGY_ITEM_PREFIX) :].strip()
        item_id = _clean_env(env.get(key))
        if label and item_id:
            pluggy_items[label] = item_id

    db_path_raw = _clean_env(env.get("DB_PATH")) or "./data/financas.db"
    pluggy_base_url = (
        _clean_env(env.get("PLUGGY_BASE_URL")) or "https://api.pluggy.ai"
    ).rstrip("/")
    wise_base_url = (
        _clean_env(env.get("WISE_BASE_URL")) or "https://api.wise.com"
    ).rstrip("/")
    app_public_url = _clean_env(env.get("APP_PUBLIC_URL"))
    if app_public_url:
        app_public_url = app_public_url.rstrip("/")

    return Settings(
        db_path=Path(db_path_raw),
        pluggy_client_id=_clean_env(env.get("PLUGGY_CLIENT_ID")),
        pluggy_client_secret=_clean_env(env.get("PLUGGY_CLIENT_SECRET")),
        pluggy_items=pluggy_items,
        pluggy_base_url=pluggy_base_url,
        pluggy_key_expires_at=_clean_env(env.get("PLUGGY_KEY_EXPIRES_AT")),
        wise_api_token=_clean_env(env.get("WISE_API_TOKEN")),
        wise_base_url=wise_base_url,
        http_timeout=_parse_float(env.get("HTTP_TIMEOUT"), 30.0),
        alerts_enabled=_parse_bool(env.get("ALERTS_ENABLED"), default=False),
        telegram_bot_token=_clean_env(env.get("TELEGRAM_BOT_TOKEN")),
        telegram_chat_id=_clean_env(env.get("TELEGRAM_CHAT_ID")),
        app_public_url=app_public_url,
        alert_high_spend_brl=_parse_float(env.get("ALERT_HIGH_SPEND_BRL"), 250.0),
    )
