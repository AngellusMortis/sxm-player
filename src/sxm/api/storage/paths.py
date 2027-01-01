"""
Where the storage roots live.

`storage_root()` (secrets and files) resolves from an explicit process
override (`configure`), the `SXM_DATA_DIR` environment variable, then
the platformdirs user data directory. `cache_root()` resolves the same
way but with its own env var (`SXM_CACHE_DIR`) and the platformdirs
user cache directory. `configure` is what the CLIs call when
`--cache-dir` is set; it overrides both roots at once.
"""

from __future__ import annotations

import os
from pathlib import Path

import platformdirs

_DATA_ENV_VAR = "SXM_DATA_DIR"
_CACHE_ENV_VAR = "SXM_CACHE_DIR"
_PROCESS_OVERRIDE: Path | None = None


def _resolve_env(env_var: str) -> Path | None:
    """Resolve `env_var` to an absolute path, or None when unset."""
    env = os.environ.get(env_var, "")
    if not env:
        return None
    root = Path(env).expanduser()
    if not root.is_absolute():
        msg = (
            f"{env_var} must be an absolute path (got {env!r}); "
            "use an absolute path or a ~-prefixed one"
        )
        raise ValueError(msg)
    return root.resolve()


def configure(root: Path | str | None) -> None:
    """Set (or clear, with None) this process's explicit storage root."""
    global _PROCESS_OVERRIDE  # noqa: PLW0603
    if root is None:
        _PROCESS_OVERRIDE = None
        return
    _PROCESS_OVERRIDE = Path(root).expanduser().resolve()


def storage_root() -> Path:
    """Resolve the storage root for this process (secrets and files)."""
    if _PROCESS_OVERRIDE is not None:
        return _PROCESS_OVERRIDE
    return _resolve_env(_DATA_ENV_VAR) or Path(platformdirs.user_data_dir("sxm-player"))


def cache_root() -> Path:
    """Resolve the cache root for this process (lineup cache)."""
    if _PROCESS_OVERRIDE is not None:
        return _PROCESS_OVERRIDE
    return _resolve_env(_CACHE_ENV_VAR) or Path(
        platformdirs.user_cache_dir("sxm-player")
    )


def secrets_root() -> Path:
    """Return the secrets subtree of the resolved storage root."""
    return storage_root() / "secrets"


def files_root() -> Path:
    """Return the files subtree of the resolved storage root."""
    return storage_root() / "files"


def default_log_file() -> Path:
    """Return the default player log file under the files subtree."""
    return files_root() / "logs" / "player.log"
