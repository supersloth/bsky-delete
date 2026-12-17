"""Configuration loading and validation."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

DEFAULT_PDS_URL = "https://bsky.social"
DEFAULT_RETENTION_DAYS = 60.0
DEFAULT_BATCH_SIZE = 10
MAX_BATCH_SIZE = 10
DEFAULT_DELAY_SECONDS = 0.2


@dataclass(frozen=True)
class Credentials:
    """Bluesky authentication credentials."""

    handle: str
    app_password: str
    pds_url: str = DEFAULT_PDS_URL


def load_credentials(
    *,
    handle: str | None = None,
    app_password: str | None = None,
    pds_url: str | None = None,
    env_file: Path | str | None = None,
) -> Credentials:
    """Load credentials from explicit arguments, environment variables, or a .env file."""
    if env_file is not None:
        load_dotenv(dotenv_path=env_file, override=False)
    else:
        load_dotenv(override=False)

    resolved_handle = (handle or os.getenv("BSKY_HANDLE") or "").strip()
    resolved_password = (app_password or os.getenv("BSKY_APP_PASSWORD") or "").strip()
    resolved_pds = (pds_url or os.getenv("BSKY_PDS_URL") or DEFAULT_PDS_URL).strip()

    missing: list[str] = []
    if not resolved_handle:
        missing.append("BSKY_HANDLE (or --handle)")
    if not resolved_password:
        missing.append("BSKY_APP_PASSWORD (or --app-password)")

    if missing:
        joined = ", ".join(missing)
        raise ValueError(
            f"Missing required Bluesky credentials: {joined}. "
            "Set them in your environment or .env file."
        )

    return Credentials(
        handle=resolved_handle,
        app_password=resolved_password,
        pds_url=resolved_pds or DEFAULT_PDS_URL,
    )
