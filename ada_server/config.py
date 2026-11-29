"""Validated configuration for the headless server."""

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Literal


class ConfigError(ValueError):
    """A configuration error whose message contains no supplied values."""


def load_secrets_file(path: Path) -> dict[str, str]:
    """Read literal KEY=VALUE assignments without shell expansion."""
    try:
        lines = path.read_text(encoding="utf-8-sig").split("\n")
    except (OSError, UnicodeError, ValueError):
        raise ConfigError("Cannot read the secrets file as UTF-8") from None

    secrets: dict[str, str] = {}
    for number, line in enumerate(lines, 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if (not sep or not re.fullmatch(r"[A-Z_][A-Z0-9_]*", key)
                or not value.strip() or not value.isprintable() or key in secrets):
            raise ConfigError(f"Invalid or duplicate secret assignment on line {number}")
        secrets[key] = value
    return secrets


@dataclass(frozen=True)
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 8000
    provider: Literal["groq", "local"] = "groq"
    state_db_path: Path = Path("ada_state.db")
    log_path: Path = Path("ada_server.log")
    cookie_secure: bool = True

    def __post_init__(self) -> None:
        if self.host not in ("127.0.0.1", "localhost", "::1"):
            raise ConfigError("Server host must be loopback (127.0.0.1, localhost, or ::1)")
        if not 1 <= self.port <= 65535:
            raise ConfigError("Server port must be between 1 and 65535")
        if self.provider not in ("groq", "local"):
            raise ConfigError("Provider must be groq or local")
