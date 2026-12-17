# API Reference

## Clients

`SXMClient` and `SXMClientAsync` implement the SiriusXM web-player API:
authentication, the channel lineup, live now-playing data, and raw HLS
playlist/segment access. Both share one implementation and expose the same
methods — sync and coroutine respectively.

::: sxm.SXMClient

::: sxm.SXMClientAsync

## Enums

The clients take their `quality` value from `QualitySize`. `RegionChoice`
only remains so code that passes a `region` keeps working; the value is no
longer used.

::: sxm.QualitySize

::: sxm.RegionChoice

## Exceptions

Errors raise from the `SXMError` family. The one the clients raise on
purpose means SXM refused a segment because the channel's stream URLs lapsed;
fetch the channel's playlist again to recover.

::: sxm.SegmentRetrievalException

## HTTP Proxy Server

The proxy re-serves SXM's HLS streams without authentication, as five
routes (playlist, AAC segment, decryption key, channel list, now playing).

::: sxm.make_http_handler

::: sxm.run_http_server

## Models

Raw SXM API payloads parse into pydantic models. `XMChannel` describes a
lineup entry; `XMLiveChannel` wraps the live now-playing data, with cut and
episode markers sorted by air time.

::: sxm.models
