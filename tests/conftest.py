"""Shared fixtures for the client tests."""

from __future__ import annotations

import asyncio
import json
import pathlib
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from sxm import SXMClient
from sxm.api.storage import configure

if TYPE_CHECKING:
    from collections.abc import Iterator

BASE_DIR = pathlib.Path(__file__).parent.absolute()
SAMPLE_DIR = BASE_DIR / "sample_data"


# storage.configure() sets a module-global override; reset it after each
# test so a --cache-dir run never leaks into the next test's resolution
@pytest.fixture(name="_reset_storage_override", autouse=True)
def _reset_storage_override_fixture() -> Iterator[None]:
    """Reset the storage process override after each test."""
    yield
    configure(None)


# Tests must never touch the real secrets/cache/files roots: default the
# storage roots to a per-test tmp dir and force the filesystem secrets
# backend, unless the test is marked live (real SXM API + real store).
# No test may read or write the default profile's auth store, live
# included: live tests read credentials only from the isolated `e2e`
# profile under a tmp storage root (see `live_credentials_fixture`).
@pytest.fixture(name="_hermetic_storage", autouse=True)
def _hermetic_storage_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """Isolate storage roots from the real user data/cache dirs."""
    # tests that resolve roots/factories themselves set their own env
    if "live" in request.keywords or "storage_paths" in request.keywords:
        return
    configure(tmp_path / "storage")
    monkeypatch.setenv("SXM_DATA_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("SXM_CACHE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("SXM_SECRETS_BACKEND", "filesystem")
    monkeypatch.setenv("SXM_SECRETS_QUIET", "1")
    monkeypatch.setenv("SXM_PROFILE", "test")
    monkeypatch.delenv("SXM_CACHE_BACKEND", raising=False)
    monkeypatch.delenv("SXM_STORAGE_BACKEND", raising=False)


# asyncio.run() (used by the async client tests) clears the thread's current
# loop, so hand each test a fresh one for late-GC'd clients' teardown.
@pytest.fixture(name="event_loop", autouse=True)
def event_loop_fixture() -> None:
    """Provide a fresh event loop for async tests."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    # deliberately not closed: clients GC'd after the test close their
    # session on it, which needs a live loop


# a few channels out of SXM's catalog, in lineup order
# every one is marked as entitled so the sample mirrors no real account
@pytest.fixture(name="channels_response")
def channels_response_fixture() -> list[dict[str, Any]]:
    """Load the sample channels response fixture."""
    with (SAMPLE_DIR / "channels.json").open() as json_file:
        return json.load(json_file)


@pytest.fixture(name="live_update_response")
def live_update_response_fixture() -> dict[str, Any]:
    """Load the sample live-update response fixture."""
    with (SAMPLE_DIR / "live_update.json").open() as json_file:
        return json.load(json_file)


@pytest.fixture(name="sxm_client")
def sxm_client_fixture(
    channels_response: list[dict[str, Any]], live_update_response: dict[str, Any]
) -> SXMClient:
    """Build a client logged in with the sample credentials."""
    sxm = SXMClient()
    get_channels = MagicMock(return_value=channels_response)

    # asyncio.coroutine deprecated this pattern; the plain async wrapper keeps
    # the same await-callable mock behavior and accepts whatever the real
    # get_channels signature allows
    async def get_channels_async(
        *_args: object, channel_type: str | None = None, **_kwargs: object
    ) -> list[dict[str, Any]]:
        # a filtered lineup is the account's library, which is empty here
        return [] if channel_type is not None else get_channels()

    sxm.get_channels = get_channels
    sxm.get_now_playing = MagicMock(return_value=live_update_response)
    sxm.async_client.get_channels = get_channels_async

    return sxm
