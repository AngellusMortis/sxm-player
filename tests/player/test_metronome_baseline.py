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
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sxm.api.credentials import Credentials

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


# Live tests read credentials only from this isolated store, never the
# default profile's: tests must not touch the user's real auth.
E2E_PROFILE = "e2e"


def _e2e_credentials() -> Credentials | None:
    """Load credentials from the isolated e2e profile store, or None."""
    import asyncio  # noqa: PLC0415

    from sxm.api.credentials import Credentials  # noqa: PLC0415
    from sxm.api.storage import configure_profile, get_secrets_backend  # noqa: PLC0415

    # pin the process to the e2e profile so nothing in the live-test
    # process ever resolves the default auth store
    configure_profile(E2E_PROFILE)
    return asyncio.run(Credentials.load(get_secrets_backend()))


def _find_credentials() -> bool:
    # set by .bin/test.sh --no-sxm-creds: report no credentials even when
    # stored credentials are present, so live tests skip
    if os.environ.get("SXM_NO_CREDS") is not None:
        return False
    creds = _e2e_credentials()
    return creds is not None and bool(creds.refresh_token)


# The isolated e2e profile store is read only inside this fixture, at
# live-test runtime — never at import/collection time, and never for
# non-live tests.
@pytest.fixture(name="live_credentials")
def live_credentials_fixture() -> None:
    """Skip unless stored credentials exist in the isolated e2e store."""
    if not _find_credentials():
        pytest.skip(
            "live check needs SXM credentials in the e2e profile store "
            "(run `sxm --profile e2e auth login`)"
        )


async def _probe_live_pair() -> tuple[
    timedelta | None, dict[str, Any], datetime, datetime
]:
    """
    Measure the metronome offset and fetch live metadata in one burst.

    bracketing the fetch with wall-clock reads so the comparison window is
    known.
    """
    client = SXMClientAsync()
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
def test_metronome_clock_shares_base_with_live_metadata(
    socket_enabled: None, live_credentials: None
) -> None:
    """Test the metronome clock sharing its time base with live metadata."""
    assert _find_credentials()

    offset, data, utc_before, utc_after = asyncio.run(_probe_live_pair())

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
