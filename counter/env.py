"""Environment configuration for the app (never the factory credentials)."""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from pathlib import Path


class ConfigurationError(RuntimeError):
    pass


@dataclass(frozen=True)
class Settings:
    app_token: str
    world_mcp_url: str
    app_state_dir: Path
    port: int = 8080
    bind: str = "127.0.0.1"


def load_settings(environ=None) -> Settings:
    env = os.environ if environ is None else environ
    # A client app must never be launched with factory or registration credentials.
    if "FACTORY_TOKEN" in env or "REGISTRATION_SECRET" in env:
        raise ConfigurationError("factory credentials are not permitted in the app environment")
    token = env.get("APP_TOKEN", "")
    world_url = env.get("WORLD_MCP_URL", "")
    if not token:
        raise ConfigurationError("APP_TOKEN is required")
    try:
        port = int(env.get("PORT", "8080"))
    except (TypeError, ValueError) as exc:
        raise ConfigurationError("PORT must be an integer") from exc
    if not 0 <= port <= 65535:
        raise ConfigurationError("PORT must be between 0 and 65535")
    state_value = env.get("APP_STATE_DIR")
    if state_value:
        state_dir = Path(state_value).expanduser().resolve()
        state_dir.mkdir(parents=True, exist_ok=True)
    else:
        state_dir = Path(tempfile.mkdtemp(prefix="larkspur-box-desk-"))
    return Settings(token, world_url, state_dir, port, "127.0.0.1")


# Alias useful to callers that prefer the shorter name.
load = load_settings
