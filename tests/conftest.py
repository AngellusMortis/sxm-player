import asyncio
import json
import pathlib
from unittest.mock import MagicMock

import pytest

from sxm import RegionChoice, SXMClient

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


@pytest.fixture
def xm_channels_response():
    with open(SAMPLE_DIR / "xm_channels.json") as json_file:
        xm_channels_response = json.load(json_file)

    return xm_channels_response["moduleList"]["modules"][0]["moduleResponse"][
        "contentData"
    ]["channelListing"]["channels"]


@pytest.fixture
def xtra_channels_response():
    with open(SAMPLE_DIR / "xtra_channels.json") as json_file:
        return json.load(json_file)


@pytest.fixture
def xm_live_channel_response():
    with open(SAMPLE_DIR / "xm_live_channel.json") as json_file:
        return json.load(json_file)


@pytest.fixture
def edge_live_update_response():
    with open(SAMPLE_DIR / "edge_live_update.json") as json_file:
        return json.load(json_file)


@pytest.fixture
def sxm_client(xm_channels_response, xm_live_channel_response):
    sxm = SXMClient("user", "password", region=RegionChoice.US)
    get_channels = MagicMock(return_value=xm_channels_response)

    # asyncio.coroutine deprecated this pattern; the plain async wrapper keeps
    # the same await-callable mock behavior and accepts whatever the real
    # get_channels signature allows
    async def get_channels_async(*_args, **_kwargs):
        return get_channels()

    sxm.get_channels = get_channels
    sxm.get_now_playing = MagicMock(return_value=xm_live_channel_response)
    sxm.async_client.get_channels = get_channels_async

    return sxm
