"""
Where the storage roots live.

`storage_root()` (secrets and files) resolves from an explicit process
override (`configure`), the `SXM_DATA_DIR` environment variable, then
the platformdirs user data directory. `cache_root()` resolves the same
way but with its own env var (`SXM_CACHE_DIR`) and the platformdirs
user cache directory. `configure` is what the CLIs call when
`--cache-dir` is set; it overrides both roots at once.

`current_profile()` resolves from an explicit process override
(`configure_profile`), the `SXM_PROFILE` environment variable, then
`"default"`; the secrets backend names its store after the profile so
profiles never share auth (see `sxm.api.storage.get_secrets_backend`).
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import platformdirs

_DATA_ENV_VAR = "SXM_DATA_DIR"
_CACHE_ENV_VAR = "SXM_CACHE_DIR"
_PROCESS_OVERRIDE: Path | None = None
_PROFILE_OVERRIDE: str | None = None

DEFAULT_PROFILE = "default"
_PROFILE_ENV_VAR = "SXM_PROFILE"
_PROFILE_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_PROFILE_MAX_LEN = 64


def validate_profile(name: str) -> str:
    """Validate a profile name, returning it unchanged or raising ValueError."""
    if not _PROFILE_RE.match(name):
        msg = (
            f"invalid profile name {name!r}: use 1-{_PROFILE_MAX_LEN} characters "
            "of letters, digits, dots, underscores, or hyphens"
        )
        raise ValueError(msg)
    if len(name) > _PROFILE_MAX_LEN:
        msg = f"profile name {name!r} is longer than {_PROFILE_MAX_LEN} characters"
        raise ValueError(msg)
    return name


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


def configure_profile(name: str | None) -> None:
    """Set (or clear, with None) this process's explicit auth profile."""
    global _PROFILE_OVERRIDE  # noqa: PLW0603
    if name is None:
        _PROFILE_OVERRIDE = None
        return
    _PROFILE_OVERRIDE = validate_profile(name)
    # spawned workers inherit the environment, not module globals: export
    # the bound profile so a worker that re-imports these modules (and loses
    # the override) resolves the same profile from the environment instead
    os.environ[_PROFILE_ENV_VAR] = _PROFILE_OVERRIDE


def current_profile() -> str:
    """Resolve the auth profile for this process."""
    if _PROFILE_OVERRIDE is not None:
        return _PROFILE_OVERRIDE
    env = os.environ.get(_PROFILE_ENV_VAR, "")
    if env:
        return validate_profile(env)
    return DEFAULT_PROFILE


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


def default_log_file(name: str = "player") -> Path:
    """Return the default log file named `name` under the files subtree."""
    return files_root() / "logs" / f"{name}.log"
