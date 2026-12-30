"""
Where the default storage root lives.

Resolution order: an explicit process override (`configure`), the
`SXM_CACHE_DIR` environment variable, then the platformdirs user cache
directory. `configure` is what the CLIs call when `--cache-dir` is set.
"""

from __future__ import annotations

import os
from pathlib import Path

import platformdirs

_ENV_VAR = "SXM_CACHE_DIR"
_PROCESS_OVERRIDE: Path | None = None


def configure(root: Path | str | None) -> None:
    """Set (or clear, with None) this process's explicit storage root."""
    global _PROCESS_OVERRIDE  # noqa: PLW0603
    if root is None:
        _PROCESS_OVERRIDE = None
        return
    _PROCESS_OVERRIDE = Path(root).expanduser().resolve()


def storage_root() -> Path:
    """Resolve the storage root for this process."""
    if _PROCESS_OVERRIDE is not None:
        return _PROCESS_OVERRIDE
    env = os.environ.get(_ENV_VAR, "")
    if env:
        root = Path(env).expanduser()
        if not root.is_absolute():
            msg = (
                f"{_ENV_VAR} must be an absolute path (got {env!r}); "
                "use an absolute path or a ~-prefixed one"
            )
            raise ValueError(msg)
        return root.resolve()
    return Path(platformdirs.user_cache_dir("sxm-player"))


def cache_root() -> Path:
    """Return the cache subtree of the resolved storage root."""
    return storage_root() / "cache"


def secrets_root() -> Path:
    """Return the secrets subtree of the resolved storage root."""
    return storage_root() / "secrets"
