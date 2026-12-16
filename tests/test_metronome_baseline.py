"""
Live metronome-baseline check (opt-in; hits the real SXM API).

Closes the residual from the 2026-12-16 roadmap: that the metronome
server-clock offset and the live metadata's `tune_time`
(`wallClockRenderTime`) share a time base, so shifting wall-clock reads by
the metronome offset lands in the base `PlayerState.update_live` anchors
against.

Skipped unless SXM credentials are available (environment or the repo's
`.env`; the values themselves are never read into pytest's fixture
display). The offsets and skews it measures are printed, in seconds, so
the actual magnitudes can be eyeballed on every live run.
"""

import asyncio
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Tuple

import pytest
from sxm import RegionChoice, SXMClientAsync, XMChannel, XMLiveChannel

from sxm_player.models import PlayerState

# the Date header behind `get_offset` has second resolution; a shared base
# shows up well inside these bounds, a different base is off by orders of
# magnitude more
MAX_METRONOME_DRIFT = timedelta(seconds=60)
# how far `tune_time` may sit in the future of the metronome clock: render
# and transit jitter only
MAX_TUNE_LEAD = timedelta(seconds=30)
# how far `tune_time` may sit in the past of the metronome clock: the
# current cut may have started a while ago (talk segments run long), but
# hours means the bases disagree
MAX_TUNE_LAG = timedelta(hours=2)
# most linear channels answer the tune endpoint with an entitlement 309
# (verified 2026-12-16: ~2/3 of the catalog); probe until one answers
MAX_CHANNEL_PROBES = 100

# fixture values are echoed by pytest on failure, so the credentials are
# deliberately kept out of fixtures; only presence, never values, is logged
ENV_FILE = Path(__file__).parent.parent / ".env"


@pytest.fixture(autouse=True)
def clean_sxm_env():
    # shadow the conftest scrub: the live check needs real credentials
    # from the environment or the repo's `.env`
    return None


def _read_env_file(path: Path) -> dict:
    values = {}
    for raw_line in path.read_text().splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip("\"'")
    return values


def _find_credentials() -> Optional[Tuple[str, str]]:
    username = os.environ.get("SXM_USERNAME")
    password = os.environ.get("SXM_PASSWORD")

    if not (username and password) and ENV_FILE.exists():
        values = _read_env_file(ENV_FILE)
        username = username or values.get("SXM_USERNAME")
        password = password or values.get("SXM_PASSWORD")

    if username and password:
        return username, password
    return None


# evaluated at import time, before the conftest env scrub fixtures run
HAS_SXM_CREDENTIALS = _find_credentials() is not None


async def _probe_live_pair(username: str, password: str, region: RegionChoice):
    """
    Measures the metronome offset and fetches live metadata in one burst,
    bracketing the fetch with wall-clock reads so the comparison window is
    known.
    """

    client = SXMClientAsync(username=username, password=password, region=region)
    try:
        await client.authenticate()

        offset = await client.get_offset()

        data = None
        utc_before = utc_after = None
        probes = 0
        async for raw_channel in client.iter_channels():
            if probes >= MAX_CHANNEL_PROBES or data is not None:
                break
            if not raw_channel.get("isAvailable"):
                continue

            probes += 1
            candidate = await client.get_now_playing(XMChannel.from_dict(raw_channel))
            if not isinstance(candidate, dict):
                continue
            if candidate.get("messages", [{}])[0].get("code") != 100:
                continue

            utc_before = datetime.now(timezone.utc)
            data = await client.get_now_playing(XMChannel.from_dict(raw_channel))
            utc_after = datetime.now(timezone.utc)

        if data is None:
            raise AssertionError(
                f"no channel returned live metadata within {probes} probes"
            )

        return offset, data, utc_before, utc_after
    finally:
        await client.close()


@pytest.fixture
def sxm_region() -> RegionChoice:
    region = (os.environ.get("SXM_REGION") or "US").upper()
    return RegionChoice(region)


@pytest.mark.live
@pytest.mark.skipif(
    not HAS_SXM_CREDENTIALS, reason="live check needs SXM credentials (env or .env)"
)
def test_metronome_clock_shares_base_with_live_metadata(socket_enabled, sxm_region):
    creds = _find_credentials()
    assert creds is not None
    username, password = creds

    offset, data, utc_before, utc_after = asyncio.run(
        _probe_live_pair(username=username, password=password, region=sxm_region)
    )

    assert offset is not None, "metronome endpoint did not produce an offset"
    assert abs(offset) <= MAX_METRONOME_DRIFT, (
        f"metronome clock drifted {offset.total_seconds():.3f}s from the Date header"
    )

    # the modules[0] element is what `handle_update_metadata_event` feeds
    # into `PlayerState.update_live`
    module = data["moduleList"]["modules"][0]
    tune_time = XMLiveChannel.from_dict(module).tune_time
    assert tune_time is not None

    # the metronome clock at the middle of the now-playing fetch
    metronome_mid = utc_before + (utc_after - utc_before) / 2 + offset
    skew = tune_time - metronome_mid

    print(f"metronome offset (metronome - Date header): {offset.total_seconds():.3f}s")
    print(f"tune_time vs metronome clock skew: {skew.total_seconds():.3f}s")

    assert skew <= MAX_TUNE_LEAD, (
        f"tune_time is {skew.total_seconds():.3f}s in the future of the metronome"
    )
    assert skew >= -MAX_TUNE_LAG, (
        f"tune_time is {-skew.total_seconds():.3f}s in the past of the metronome"
    )

    # end-to-end through the production state machinery: the offset rides
    # the raw-live tuple out and cancels at radio_time, which should ride
    # along from tune_time instead of the shifted wall clock
    state = PlayerState()
    state.update_offset(offset)
    state.update_live(module)

    _, time_offset, _, server_offset = state.get_raw_live()
    assert server_offset == offset
    assert time_offset is not None

    radio_time = state.radio_time
    assert radio_time is not None
    radio_delta = radio_time - tune_time
    print(f"radio_time vs tune_time delta: {radio_delta.total_seconds():.3f}s")
    assert timedelta(seconds=-5) <= radio_delta <= MAX_TUNE_LEAD, (
        f"radio_time drifted {radio_delta.total_seconds():.3f}s from tune_time"
    )
