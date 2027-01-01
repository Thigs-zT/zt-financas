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
    """Runtime settings for zT Finanças sync and storage."""

    db_path: Path = Path("./data/financas.db")
    pluggy_client_id: str | None = field(default=None, repr=False)
    pluggy_client_secret: str | None = field(default=None, repr=False)
    pluggy_items: dict[str, str] = field(default_factory=dict)
    pluggy_base_url: str = "https://api.pluggy.ai"
    pluggy_key_expires_at: str | None = None
    wise_api_token: str | None = field(default=None, repr=False)
    wise_base_url: str = "https://api.wise.com"
    http_timeout: float = 30.0


def _clean_env(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped if stripped else None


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

    timeout_raw = _clean_env(env.get("HTTP_TIMEOUT"))
    http_timeout = float(timeout_raw) if timeout_raw else 30.0

    return Settings(
        db_path=Path(db_path_raw),
        pluggy_client_id=_clean_env(env.get("PLUGGY_CLIENT_ID")),
        pluggy_client_secret=_clean_env(env.get("PLUGGY_CLIENT_SECRET")),
        pluggy_items=pluggy_items,
        pluggy_base_url=pluggy_base_url,
        pluggy_key_expires_at=_clean_env(env.get("PLUGGY_KEY_EXPIRES_AT")),
        wise_api_token=_clean_env(env.get("WISE_API_TOKEN")),
        wise_base_url=wise_base_url,
        http_timeout=http_timeout,
    )
