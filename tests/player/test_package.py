"""Tests for the player package entry points."""

from __future__ import annotations

import importlib
import pkgutil
import sys
from typing import TYPE_CHECKING

import sxm.player

if TYPE_CHECKING:
    import pytest

# submodules (and subpackages) that get imported anywhere in the process
# attach to the root package object; they are addressable but not part of
# the declared re-export surface
SUBMODULES = {module.name for module in pkgutil.iter_modules(sxm.player.__path__)}


def test_all_entries_resolve() -> None:
    """Test every sxm.player.__all__ entry resolving to an attribute."""
    # the root package is the public API surface; every __all__ entry must
    # name a real importable object, so a removed or renamed export fails
    # loudly instead of silently shipping a dangling name
    for name in sxm.player.__all__:
        assert hasattr(sxm.player, name), name


def test_public_surface_matches_all() -> None:
    """Test sxm.player public names matching __all__ plus its submodules."""
    # catches names leaking into the public surface without being declared:
    # anything importable from `sxm.player` that is not underscore-prefixed
    # must be either an intentional re-export or a real submodule
    # (`annotations` is the `__future__` feature flag, not an export)
    actual = {name for name in dir(sxm.player) if not name.startswith("_")} - {
        "annotations"
    }
    stray = actual - set(sxm.player.__all__) - SUBMODULES

    assert stray == set()


def test_players_init_exports_debug_player() -> None:
    """Test sxm.player.players importing DebugPlayer from the debug module."""
    # the debug module ships with the package, so the try block resolves
    # and the except fallback stays unexercised
    from sxm.player.debug.player import DebugPlayer as DebugPlayerClass  # noqa: PLC0415
    from sxm.player.players import DebugPlayer  # noqa: PLC0415

    assert DebugPlayer is DebugPlayerClass


def test_players_init_falls_back_without_debug_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test sxm.player.players setting DebugPlayer to None when debug is absent."""
    # the published package omits debug.py: the ImportError fallback must
    # leave DebugPlayer as None instead of breaking the import. A None
    # sys.modules entry makes the `from ... import` raise ImportError.
    import sxm.player.players as players_module  # noqa: PLC0415

    with monkeypatch.context() as patched:
        patched.setitem(sys.modules, "sxm.player.debug.player", None)
        reloaded = importlib.reload(players_module)

    assert reloaded.DebugPlayer is None

    # restore the real export for later tests
    importlib.reload(players_module)


def test_workers_init_exports_debug_worker() -> None:
    """Test sxm.player.workers importing DebugWorker from the debug module."""
    # the debug module ships with the package, so the try block resolves
    # and the except fallback stays unexercised
    from sxm.player.debug.worker import DebugWorker as DebugWorkerClass  # noqa: PLC0415
    from sxm.player.workers import DebugWorker  # noqa: PLC0415

    assert DebugWorker is DebugWorkerClass


def test_workers_init_falls_back_without_debug_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test sxm.player.workers setting DebugWorker to None when debug is absent."""
    # the published package omits debug.py: the ImportError fallback must
    # leave DebugWorker as None instead of breaking the import. A None
    # sys.modules entry makes the `from ... import` raise ImportError.
    import sxm.player.workers as workers_module  # noqa: PLC0415

    with monkeypatch.context() as patched:
        patched.setitem(sys.modules, "sxm.player.debug.worker", None)
        reloaded = importlib.reload(workers_module)

    assert reloaded.DebugWorker is None

    # restore the real export for later tests
    importlib.reload(workers_module)
