"""Environment-driven configuration.

Fail loud: library identity has NO default. A wrong-but-plausible default would
silently write another user's citations into whatever library happened to be
configured, which is exactly the failure this plugin exists to prevent.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

REQUIRED_VARS = (
    "ZOTERO_API_KEY",
    "ZOTERO_LIBRARY_ID",
    "ZOTERO_WEBSOURCES_COLLECTION_KEY",
)

DEFAULT_SECRETS_FILE = "~/.config/zotero-provenance/secrets.env"


class ConfigError(RuntimeError):
    """Raised when required configuration is absent or malformed."""


@dataclass(frozen=True)
class Config:
    api_key: str
    library_id: str
    library_type: str
    collection_key: str
    state_dir: Path

    @property
    def db_path(self) -> Path:
        return self.state_dir / "url_index.db"

    @property
    def log_path(self) -> Path:
        return self.state_dir / "capture.log"


def _expand_home(path: str, env: Mapping[str, str]) -> Path:
    """Expand a leading `~` with the HOME of `env`, as the shell would.

    `Path.expanduser` reads the PROCESS environment, so a mapping that carries
    its own HOME was resolved under someone else's. Only when the mapping has
    no HOME at all does the process HOME stand in. An empty HOME expands to
    nothing, as `$HOME/...` does in hooks/lib.sh, giving `/...`, not a path
    relative to whatever directory the hook happens to run in.
    """
    home = env.get("HOME")
    if home is not None and (path == "~" or path.startswith("~/")):
        return Path(home + path[1:])
    return Path(path).expanduser()


def _state_dir(env: Mapping[str, str]) -> Path:
    explicit = env.get("ZOTERO_CAPTURE_STATE_DIR")
    if explicit:
        return _expand_home(explicit, env)
    # XDG Base Directory spec: a relative XDG_STATE_HOME is invalid and must
    # be ignored; using it would move the index and log with the hook's cwd.
    xdg = _expand_home(env.get("XDG_STATE_HOME") or "", env)
    base = xdg if xdg.is_absolute() else _expand_home("~/.local/state", env)
    return base / "zotero-provenance"


def _secrets_file(env: Mapping[str, str]) -> str:
    """The credentials file the hooks source: ${ZOTERO_SECRETS_FILE:-default}."""
    return env.get("ZOTERO_SECRETS_FILE") or DEFAULT_SECRETS_FILE


def load_config(env: Mapping[str, str] | None = None) -> Config:
    """Build a Config from the environment, or raise ConfigError naming what is missing."""
    env = os.environ if env is None else env
    missing = [name for name in REQUIRED_VARS if not env.get(name)]
    if missing:
        raise ConfigError(
            "missing required environment variable(s): "
            + ", ".join(missing)
            + f"\nSet them in your shell or in {_secrets_file(env)}"
            + " (run `/zotero-setup` to create it)."
        )
    # Identifiers and keys never contain whitespace. A CR here is what a
    # secrets file saved with CRLF line endings leaves after `source`, and
    # nothing downstream names it: httpx refuses the URL on every capture.
    # The value is not echoed: one of these is the API key.
    for name in REQUIRED_VARS:
        if any(c.isspace() or not c.isprintable() for c in env[name]):
            raise ConfigError(
                f"{name} contains whitespace or a control character."
                f"\nIf it comes from {_secrets_file(env)}, re-save that file"
                " with Unix (LF) line endings: CRLF leaves a carriage return"
                " at the end of every value."
            )
    library_type = env.get("ZOTERO_LIBRARY_TYPE", "user")
    if library_type not in ("user", "group"):
        raise ConfigError(f"ZOTERO_LIBRARY_TYPE must be 'user' or 'group', got {library_type!r}")
    return Config(
        api_key=env["ZOTERO_API_KEY"],
        library_id=env["ZOTERO_LIBRARY_ID"],
        library_type=library_type,
        collection_key=env["ZOTERO_WEBSOURCES_COLLECTION_KEY"],
        state_dir=_state_dir(env),
    )
