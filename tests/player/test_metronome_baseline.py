"""
Live metronome-baseline check (opt-in; hits the real SXM API).

Verifies the two clocks the player relies on agree: the edge-gateway
metronome offset (`SXMClientAsync.get_offset`) and the live channel
timeline (`get_now_playing`), whose cut timestamps live in the radio's
time base. Asserts the measured offset is sane and that a fresh
`PlayerState` fed both values lands its radio clock in the same base.

Skipped unless SXM credentials are available (environment or the repo's
`.env`; the values themselves are never read into pytest's fixture
display). The offsets and skews it measures are printed, in seconds, so
the actual magnitudes can be eyeballed on every live run.
"""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from sxm import SXMClientAsync, XMChannel, XMLiveChannel
from sxm.player.models import PlayerState

# the Date header behind `get_offset` has second resolution; a shared base
# shows up well inside these bounds, a different base is off by orders of
# magnitude more
MAX_METRONOME_DRIFT = timedelta(seconds=60)
# how far the cut on air may sit in the future of the metronome clock:
# timestamp and transit jitter only
MAX_CUT_LEAD = timedelta(seconds=30)
# how far the cut on air may sit in the past of the metronome clock: the
# current cut may have started a while ago (talk segments run long), but
# hours means the bases disagree
MAX_CUT_LAG = timedelta(hours=2)
# `radio_time` rides the metronome clock, so after the probe it sits only
# the probe's own duration away from the metronome reading taken mid-run
MAX_RADIO_DRIFT = timedelta(seconds=30)
# many channels are unentitled and answer without a live timeline; probe
# until one does
MAX_CHANNEL_PROBES = 100

# fixture values are echoed by pytest on failure, so the credentials are
# deliberately kept out of fixtures; only presence, never values, is logged
ENV_FILE = Path(__file__).parent.parent.parent / ".env"


@pytest.fixture(name="clean_sxm_env", autouse=True)
def clean_sxm_env_fixture() -> None:
    # shadow the conftest scrub: the live check needs real credentials
    # from the environment or the repo's `.env`
    """Remove SXM credentials from the environment."""
    return


def _read_env_file(path: Path) -> dict[str, Any]:
    values = {}
    for raw_line in path.read_text().splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip("\"'")
    return values


def _find_credentials() -> tuple[str, str] | None:
    # set by .bin/test.sh --no-sxm-creds: report no credentials even when the
    # env vars or the repo .env file are present, so live tests skip
    if os.environ.get("SXM_NO_CREDS") is not None:
        return None

    username = os.environ.get("SXM_USERNAME")
    password = os.environ.get("SXM_PASSWORD")

    if (username is None or password is None) and ENV_FILE.exists():
        values = _read_env_file(ENV_FILE)
        username = username or values.get("SXM_USERNAME")
        password = password or values.get("SXM_PASSWORD")

    if username is not None and password is not None:
        return username, password  # type: ignore[ty:unsound-return]  # values.get returns Any
    return None


# evaluated at import time, before the conftest env scrub fixtures run
HAS_SXM_CREDENTIALS = _find_credentials() is not None


async def _probe_live_pair(
    username: str, password: str
) -> tuple[timedelta | None, dict[str, Any], datetime, datetime]:
    """
    Measure the metronome offset and fetch live metadata in one burst.

    bracketing the fetch with wall-clock reads so the comparison window is
    known.
    """
    client = SXMClientAsync(username=username, password=password)
    try:
        await client.authenticate()

        offset = await client.get_offset()

        data = None
        utc_before = utc_after = None
        probes = 0
        async for raw_channel in client.iter_channels():
            if probes >= MAX_CHANNEL_PROBES or data is not None:
                break
            channel = XMChannel.from_dict(raw_channel)
            if not channel.is_available:
                continue

            probes += 1
            candidate = await client.get_now_playing(channel)
            if candidate is None:
                continue

            utc_before = datetime.now(UTC)
            data = await client.get_now_playing(channel)
            utc_after = datetime.now(UTC)

        if data is None:
            msg = f"no channel returned live metadata within {probes} probes"
            raise AssertionError(msg)

        assert utc_before is not None
        assert utc_after is not None
        return offset, data, utc_before, utc_after
    finally:
        await client.close()


@pytest.mark.live
@pytest.mark.skipif(
    not HAS_SXM_CREDENTIALS, reason="live check needs SXM credentials (env or .env)"
)
def test_metronome_clock_shares_base_with_live_metadata(socket_enabled: None) -> None:
    """Test the metronome clock sharing its time base with live metadata."""
    creds = _find_credentials()
    assert creds is not None
    username, password = creds

    offset, data, utc_before, utc_after = asyncio.run(
        _probe_live_pair(username=username, password=password)
    )

    assert offset is not None, "metronome endpoint did not produce an offset"
    assert abs(offset) <= MAX_METRONOME_DRIFT, (
        f"metronome clock drifted {offset.total_seconds():.3f}s from the Date header"
    )

    # the payload is what `handle_update_metadata_event` feeds into
    # `PlayerState.update_live`; the cut on air is the newest cut marker
    live = XMLiveChannel.from_dict(data)
    assert live.cut_markers, "live timeline carried no cut markers"
    latest_cut = live.cut_markers[-1]

    # the metronome clock at the middle of the now-playing fetch
    metronome_mid = utc_before + (utc_after - utc_before) / 2 + offset
    skew = latest_cut.time - metronome_mid

    print(f"metronome offset (metronome - Date header): {offset.total_seconds():.3f}s")
    print(f"latest cut vs metronome clock skew: {skew.total_seconds():.3f}s")

    assert skew <= MAX_CUT_LEAD, (
        f"latest cut is {skew.total_seconds():.3f}s in the future of the metronome"
    )
    assert skew >= -MAX_CUT_LAG, (
        f"latest cut is {-skew.total_seconds():.3f}s in the past of the metronome"
    )

    # end-to-end through the production state machinery: the offset rides
    # the raw-live tuple out and shifts every wall-clock read into the
    # radio's time base, so `radio_time` lands on the metronome clock
    state = PlayerState()
    state.update_offset(offset)
    state.update_live(data)

    start_time, time_offset, _, server_offset = state.get_raw_live()
    assert server_offset == offset
    # edge payloads carry no wall-clock render time, so the state's time
    # offset slot stays empty and the radio clock rides the metronome alone
    assert time_offset is None
    assert start_time is not None

    radio_time = state.radio_time
    assert radio_time is not None
    radio_delta = radio_time - metronome_mid
    print(f"radio_time vs metronome clock delta: {radio_delta.total_seconds():.3f}s")
    assert abs(radio_delta) <= MAX_RADIO_DRIFT, (
        f"radio_time drifted {radio_delta.total_seconds():.3f}s from the metronome"
    )
