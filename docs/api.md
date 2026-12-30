# API Reference

## Clients

`SXMClient` and `SXMClientAsync` implement the SiriusXM web-player API: authentication, the channel lineup, live now-playing data, on-demand shows and episodes, and raw HLS playlist/segment access. Both share one implementation and expose the same methods — sync and coroutine respectively.

::: sxm.SXMClient

::: sxm.SXMClientAsync

## Enums

The clients take their `quality` value from `QualitySize`.

::: sxm.QualitySize

## Exceptions

Errors raise from the `SXMError` family. The one the clients raise on purpose means SXM refused a segment because the channel's stream URLs lapsed; fetch the channel's playlist again to recover.

::: sxm.SXMError

::: sxm.SegmentRetrievalException

## HTTP Proxy Server

The proxy re-serves SXM's HLS streams without authentication under the unified `/api/channels/` API, and exposes on-demand shows and episodes under `/api/shows/` and `/api/episodes/`. The API describes itself: a hand-maintained OpenAPI 3.0 schema (built by `build_openapi_spec`) is served at `/api/docs/openapi.json`, with Swagger UI at `/api/docs/`. `OPENAPI_URL` and `DOCS_URL` hold those two paths. For how the server works internally — routes, decryption, audio streaming and the PyAV transcoder — see the [HTTP Server](http-server.md) page.

::: sxm.build_openapi_spec

::: sxm.OPENAPI_URL

::: sxm.DOCS_URL

::: sxm.make_apis

::: sxm.make_http_application

::: sxm.make_http_dispatcher

::: sxm.trailing_slash_middleware

::: sxm.run_http_server

## Storage

Key/value storage for the channel lineup cache and future secrets, plus file storage: three interfaces (`CacheBackend`, `SecretsBackend`, `StorageBackend`), a filesystem implementation rooted at the storage root, and factories that pick it.

::: sxm.api.storage

## Models

Raw SXM API payloads parse into pydantic models. `XMChannel` describes a lineup entry; `XMLiveChannel` wraps the live now-playing data, with cut and episode markers sorted by air time. Both read the payloads as SXM sends them: pass a dictionary from `get_channels()` to `XMChannel.from_dict` and the one from `get_now_playing()` to `XMLiveChannel.from_dict`.

::: sxm.models
