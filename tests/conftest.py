import asyncio
import json
import pathlib
from unittest.mock import MagicMock

import pytest

from sxm import SXMClient

BASE_DIR = pathlib.Path(__file__).parent.absolute()
SAMPLE_DIR = BASE_DIR / "sample_data"


# asyncio.run() (used by the sync client tests) clears the thread's current
# loop, so hand each test a fresh one for late-GC'd clients and make_sync.
@pytest.fixture(autouse=True)
def event_loop():
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    # deliberately not closed: clients GC'd after the test call close_session
    # through make_sync, which needs a live loop


# a few channels out of SXM's catalog, in lineup order
# every one is marked as entitled so the sample mirrors no real account
@pytest.fixture
def channels_response():
    with open(SAMPLE_DIR / "channels.json") as json_file:
        return json.load(json_file)


@pytest.fixture
def live_update_response():
    with open(SAMPLE_DIR / "live_update.json") as json_file:
        return json.load(json_file)


@pytest.fixture
def sxm_client(channels_response, live_update_response):
    sxm = SXMClient("user", "password")
    get_channels = MagicMock(return_value=channels_response)

    # asyncio.coroutine deprecated this pattern; the plain async wrapper keeps
    # the same await-callable mock behavior and accepts whatever the real
    # get_channels signature allows
    async def get_channels_async(*_args, channel_type=None, **_kwargs):
        # a filtered lineup is the account's library, which is empty here
        return [] if channel_type is not None else get_channels()

    sxm.get_channels = get_channels
    sxm.get_now_playing = MagicMock(return_value=live_update_response)
    sxm.async_client.get_channels = get_channels_async

    return sxm
