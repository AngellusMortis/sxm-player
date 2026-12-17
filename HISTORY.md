# History

## Unreleased

* Moves every SXM request onto the edge-gateway API the SXM web player uses; the legacy `player.siriusxm.com` API is no longer contacted
* Live channels tune the way the web player does, which brings back channels the legacy API could no longer tune (SiriusXM Turbo, for example)
* Live playlists are a sliding window over the newest 30 segments, with segments listed under `live/<channel guid>/<stream>/` and keys named `/key/<key-id>`
* `get_now_playing` and `update_handler` keep their data shape, now built from the web player's live timeline; `update_handler` gets fresh data on every playlist reload, about every 10 seconds
* `authenticate()` no longer raises: it returns `False` when SXM rejects the login or cannot be reached, and session tokens renew on their own afterwards
* `region` and `--region` are still accepted but no longer do anything
* Back-to-back sync client calls no longer reuse a connection from the previous call's event loop, which made their first attempt fail
* Closing a client whose event loop has already closed (right after the sync `iter_channels()`, for example) no longer raises `Event loop is closed`
* Removes `HLS_AES_KEY`, `AuthenticationError`, `ConfigurationError`, `get_configuration()`, `configuration`, `urls`, `sxmak_token`, `gup_id`, `get_hls_root()`, `get_primary_hls_root()`, `get_secondary_hls_root()` and the proxy's `/key/1` route

## 0.2.8 (2021-07-24)

* Precache m3u8 playlists

## 0.2.7 (2021-07-23)

* Adds caching of HLS chunks to HLS proxy to make it more resilient to network issues
* HLS chunk caching can be disabled with `-n` or `--no-precache`
* Speeds up `XMLiveChannel.get_latest_cut`

## 0.2.6 (2021-07-17)

* Fixes secondary HLS URL generation

## 0.2.5 (2021-07-16)

* Pulls `tune_time` from `wallClockRenderTime`
* Adds `primary_hls` and `seconary_hls`
* Adds quality selection
* Overhauls time/datetime management
* Adds automatic failover to secondary HLS

## 0.2.4 (2021-07-15)

* Fixes pydantic issue in `XMLiveChannel`
* Adjusts selected HLS stream to (hopefully) fix `radio_time`
* Switches HTTP server to using `aiohttp`
* Adds `SXMClientAsync`

## 0.2.3 (2021-07-15)

* Splits typer params out into seperate variables

## 0.2.2 (2021-07-15)

* Adds type stubs

## 0.2.0 (2021-07-15)

* Fixes authentication (thanks @Lustyn)
* Replaces setuptools with filt
* Replaces click with typer
* Replaces requests with httpx
* Updates linting
* Replaces TravisCI with Github Actions
* Adds Pydantic for SXM models

## 0.1.0 (2018-12-25)

* First release on PyPI.
