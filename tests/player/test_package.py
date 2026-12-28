"""Tests for the player package entry points."""

from __future__ import annotations

import pkgutil

import sxm.player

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
