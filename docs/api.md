# API Reference

## Clients

`SXMClient` and `SXMClientAsync` implement the SiriusXM web-player API:
authentication, the channel lineup, live now-playing data, and raw HLS
playlist/segment access. Both share one implementation and expose the same
methods — sync and coroutine respectively.

::: sxm.SXMClient

::: sxm.SXMClientAsync

## Enums

The clients take `region` and `quality` values from two enums:

::: sxm.RegionChoice

::: sxm.QualitySize

## Exceptions

Errors raise from the `SXMError` family — re-authenticate (or reset the
session, then re-authenticate) to recover.

::: sxm.AuthenticationError

::: sxm.SegmentRetrievalException

## HTTP Proxy Server

The proxy re-serves SXM's HLS streams without authentication, as four
routes (playlist, AAC segment, decryption key, channel list).

::: sxm.make_http_handler

::: sxm.run_http_server

## Models

Raw SXM API payloads parse into pydantic models. `XMChannel` describes a
lineup entry; `XMLiveChannel` wraps the live now-playing data, with cut and
episode markers sorted by air time.

::: sxm.models
