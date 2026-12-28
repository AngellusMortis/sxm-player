"""
Hand-maintained OpenAPI 3.0 description of the `/api/` proxy API.

The spec is assembled in code instead of through a docs library: the route
list is small and stable, and the payload schemas are the pydantic models
the CLI and the HTTP API already share (`sxm.api.payloads`). Each model
exports its own JSON schema, so the spec cannot drift from the payloads,
and `tests/test_http.py` pins the two sides together: every documented
route the handler registers appears in the spec and every `$ref` the spec
makes resolves.

The spec covers exactly the `/api/` routes the docs catalog — everything
under `/api/channels/`, `/api/shows/` and `/api/episodes/`. The AES-128
key route is left out because it stays unprefixed at `/key/{id}/`, outside
the `/api/` namespace; the docs' own routes (`DOCS_URL`, `OPENAPI_URL`)
are left out because a document does not need to catalog itself.

The spec is served at `OPENAPI_URL` and browsable through Swagger UI at
`DOCS_URL` (the UI's assets load from the unpkg CDN, so the page needs
internet access — so do the streams it documents).
"""

from __future__ import annotations

from typing import Any

from sxm.models import XMChannel

from .payloads import (
    EpisodePayload,
    NowPlayingPayload,
    ShowDetailPayload,
    ShowPayload,
)
from .routing import _ROUTE_PARAM_RE

__all__ = [
    "DOCS_URL",
    "OPENAPI_URL",
    "SWAGGER_UI_HTML",
    "build_openapi_spec",
    "spec_path",
]

# where the proxy serves the Swagger UI page and the spec it reads
DOCS_URL = "/api/docs/"
OPENAPI_URL = "/api/docs/openapi.json"

# the Swagger UI page; its assets come from the unpkg CDN so nothing is
# vendored into the package. The spec url stays relative so the page works
# behind any host and port the proxy is mounted on
SWAGGER_UI_HTML = """\
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>sxm proxy API docs</title>
<link rel="stylesheet" href="https://unpkg.com/swagger-ui-dist@5/swagger-ui.css">
</head>
<body>
<div id="swagger-ui"></div>
<script src="https://unpkg.com/swagger-ui-dist@5/swagger-ui-bundle.js"></script>
<script>
window.onload = () => {
  window.ui = SwaggerUIBundle({
    url: "openapi.json",
    dom_id: "#swagger-ui",
    deepLinking: true,
  });
};
</script>
</body>
</html>
"""


def spec_path(route_path: str) -> str:
    """
    Rewrites a route path template into its OpenAPI spelling

    Route templates may carry a regex per parameter (`{tail:.+[^/]}`);
    OpenAPI paths take only the bare `{name}`, so any declared pattern is
    dropped.
    """

    return _ROUTE_PARAM_RE.sub(lambda match: "{" + match.group(1) + "}", route_path)


def _path_param(name: str, description: str) -> dict[str, Any]:
    """Builds one required string path parameter"""

    return {
        "name": name,
        "in": "path",
        "required": True,
        "description": description,
        "schema": {"type": "string"},
    }


def _channel_param() -> dict[str, Any]:
    return _path_param(
        "channel_id",
        "Channel name, url id (`octane`), channel number, or GUID",
    )


def _query_param(
    name: str, description: str, *, required: bool = False
) -> dict[str, Any]:
    """Builds one string query parameter"""

    return {
        "name": name,
        "in": "query",
        "required": required,
        "description": description,
        "schema": {"type": "string"},
    }


def _icy_param() -> dict[str, Any]:
    """Builds the opt-in `Icy-MetaData` request header parameter"""

    return {
        "name": "Icy-MetaData",
        "in": "header",
        "required": False,
        "description": "Send `1` to interleave icecast metadata blocks into the audio",
        "schema": {"type": "string", "enum": ["1"]},
    }


def _range_param() -> dict[str, Any]:
    """Builds the optional single byte-range request header parameter"""

    return {
        "name": "Range",
        "in": "header",
        "required": False,
        "description": "A single byte range to fetch, e.g. `bytes=0-1023`",
        "schema": {"type": "string"},
    }


def _file_response_headers() -> dict[str, Any]:
    """Builds the length and range headers a finite audio file answers with"""

    return {
        "Content-Length": {
            "description": "Total number of bytes in the audio file",
            "schema": {"type": "string"},
        },
        "Accept-Ranges": {
            "description": "Always `bytes`: single byte ranges are supported",
            "schema": {"type": "string", "enum": ["bytes"]},
        },
        "Content-Disposition": {
            "description": "Suggested filename for saved downloads",
            "schema": {"type": "string"},
        },
    }


def _icy_response_headers() -> dict[str, Any]:
    """Builds the ICY headers a continuous stream answers with"""

    return {
        "icy-name": {"description": "Channel name", "schema": {"type": "string"}},
        "icy-genre": {
            "description": "Channel genre, when set",
            "schema": {"type": "string"},
        },
        "icy-pub": {
            "description": "Always `0`: the stream is not publicly listed",
            "schema": {"type": "string", "enum": ["0"]},
        },
        "icy-metaint": {
            "description": (
                "Bytes of audio between ICY metadata blocks; present only "
                "when the request asked for metadata"
            ),
            "schema": {"type": "string", "enum": ["16000"]},
        },
    }


def _json_response(description: str, schema: dict[str, Any]) -> dict[str, Any]:
    """Builds an `application/json` response"""

    return {
        "description": description,
        "content": {"application/json": {"schema": schema}},
    }


def _binary_response(
    content_type: str, description: str, headers: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Builds a non-JSON response whose body is raw bytes or text"""

    response: dict[str, Any] = {
        "description": description,
        "content": {content_type: {"schema": {"type": "string", "format": "binary"}}},
    }
    if headers is not None:
        response["headers"] = headers
    return response


def _empty_response(description: str) -> dict[str, Any]:
    """Builds a response that carries no body"""

    return {"description": description}


def _is_null_schema(node: dict[str, Any]) -> bool:
    """True for the `{"type": "null"}` branch pydantic emits for optionals"""

    return bool(isinstance(node, dict) and node.get("type") == "null")


def _to_openapi_30(
    node: dict[str, Any] | list[Any] | object,
) -> dict[str, Any] | list[Any] | object:
    """
    Rewrites pydantic's JSON Schema output into OpenAPI 3.0 spelling

    pydantic v2 emits JSON Schema 2020-12: optional fields are an `anyOf`
    of the field's schema and `{"type": "null"}` where OpenAPI 3.0 wants
    `nullable: true` on the field itself. The rest of the dialect the
    payload models use (types, `$ref`s, items, enums, defaults) is shared.
    """

    if isinstance(node, list):
        return [_to_openapi_30(item) for item in node]
    if not isinstance(node, dict):
        return node

    node = {key: _to_openapi_30(value) for key, value in node.items()}

    branches = node.get("anyOf")
    if isinstance(branches, list):
        non_null = [branch for branch in branches if not _is_null_schema(branch)]
        if len(non_null) == len(branches):
            return node
        if len(non_null) == 1 and isinstance(non_null[0], dict):
            node.pop("anyOf")
            node = {**non_null[0], **node}
        else:
            node["anyOf"] = non_null
        node["nullable"] = True
    return node


def _components() -> dict[str, Any]:
    """
    Builds the schema components out of the shared pydantic payload models

    Each model exports its own JSON schema (nested models included, their
    `$ref`s rewritten to point into `components/schemas`), so what the
    spec promises is what the payloads serialize.
    """

    schemas: dict[str, Any] = {}
    for model in (
        XMChannel,
        NowPlayingPayload,
        ShowPayload,
        EpisodePayload,
        ShowDetailPayload,
    ):
        # nested models land in `$defs` under the ref template; lift them
        # into the shared components instead of nesting them per model
        schema = model.model_json_schema(ref_template="#/components/schemas/{model}")
        nested = schema.pop("$defs", {})
        schemas.update(
            {
                name: _to_openapi_30(nested_schema)
                for name, nested_schema in nested.items()
            }
        )
        schemas[model.__name__] = _to_openapi_30(schema)
    return {"schemas": schemas}


def build_openapi_spec() -> dict[str, Any]:
    """Builds the OpenAPI 3.0 document describing the proxy's routes"""

    return {
        "openapi": "3.0.3",
        "info": {
            "title": "sxm proxy API",
            "description": (
                "The unauthenticated re-serve of SiriusXM's HLS streams. "
                "One canonical URL per route: directories and documents "
                "carry a trailing slash (a missing one answers with a `308 "
                "Permanent Redirect`), audio files never do."
            ),
            # the distribution version lives in git tags (hatch-vcs), so
            # the spec carries a placeholder until a runtime version exists
            "version": "0.0.0",
        },
        "paths": {
            "/api/channels/": {
                "get": {
                    "tags": ["Channels"],
                    "summary": "List the channel lineup",
                    "operationId": "getChannels",
                    "parameters": [
                        _query_param(
                            "channel_type",
                            "Lineup filter: `music`, `talk`, `sports`, "
                            "`in-library`, a genre filter id like `music--rock`, "
                            "or a raw filter id",
                        ),
                        _query_param(
                            "sort",
                            "Sort order id: `ALPHABETICAL_ASC`, "
                            "`CHANNEL_NUMBER_ASC`, or `RECENTLY_PLAYED`",
                        ),
                    ],
                    "responses": {
                        "200": _json_response(
                            "The raw catalog JSON SXM serves, XTRA channels "
                            "included; each entry maps to an `XMChannel` "
                            "through `XMChannel.from_dict`",
                            {
                                "type": "array",
                                "items": {"type": "object"},
                            },
                        ),
                        "503": _empty_response(
                            "SXM is unreachable or the session is broken"
                        ),
                    },
                }
            },
            "/api/channels/{channel_id}/": {
                "get": {
                    "tags": ["Channels"],
                    "summary": "Describe one channel",
                    "operationId": "getChannel",
                    "parameters": [_channel_param()],
                    "responses": {
                        "200": _json_response(
                            "The channel",
                            {"$ref": "#/components/schemas/XMChannel"},
                        ),
                        "404": _empty_response("No channel matches the id"),
                    },
                }
            },
            "/api/channels/{channel_id}/now-playing/": {
                "get": {
                    "tags": ["Channels"],
                    "summary": "Report the cut currently airing",
                    "operationId": "getNowPlaying",
                    "parameters": [_channel_param()],
                    "responses": {
                        "200": _json_response(
                            "The live now-playing snapshot",
                            {"$ref": "#/components/schemas/NowPlayingPayload"},
                        ),
                        "404": _empty_response("No channel matches the id"),
                        "422": _json_response(
                            "XTRA channels stream curated clips on demand "
                            "and never have live now-playing data",
                            {
                                "type": "object",
                                "properties": {"error": {"type": "string"}},
                            },
                        ),
                        "500": _empty_response("SXM's live payload is malformed"),
                        "503": _empty_response(
                            "SXM has no live data for the channel, or is unreachable"
                        ),
                    },
                }
            },
            "/api/channels/{channel_id}/live.m3u8": {
                "get": {
                    "tags": ["Channels"],
                    "summary": "Play the channel's HLS playlist",
                    "operationId": "getLivePlaylist",
                    "parameters": [_channel_param()],
                    "responses": {
                        "200": _binary_response(
                            "application/x-mpegURL",
                            "The HLS playlist, byte-identical to what SXM "
                            "produces; its relative segment and key URIs "
                            "resolve against the proxy",
                        ),
                        "404": _empty_response("No channel matches the id"),
                        "503": _empty_response("The playlist does not resolve"),
                    },
                }
            },
            "/api/channels/{channel_id}/live.aac": {
                "get": {
                    "tags": ["Channels"],
                    "summary": "Play the channel as a continuous AAC stream",
                    "description": (
                        "One endless ADTS stream of the decrypted segments, "
                        "for players that speak plain audio urls instead of "
                        "HLS"
                    ),
                    "operationId": "getLiveAac",
                    "parameters": [_channel_param(), _icy_param()],
                    "responses": {
                        "200": _binary_response(
                            "audio/aac",
                            "The continuous decrypted AAC stream",
                            headers=_icy_response_headers(),
                        ),
                        "404": _empty_response("No channel matches the id"),
                    },
                }
            },
            "/api/channels/{channel_id}/live.mp3": {
                "get": {
                    "tags": ["Channels"],
                    "summary": "Play the channel as a live-transcoded MP3 stream",
                    "description": (
                        "One `ffmpeg` process per listener transcodes the "
                        "AAC stream to MP3, so the route needs `ffmpeg` on "
                        "the server"
                    ),
                    "operationId": "getLiveMp3",
                    "parameters": [_channel_param(), _icy_param()],
                    "responses": {
                        "200": _binary_response(
                            "audio/mpeg",
                            "The transcoded MP3 stream",
                            headers=_icy_response_headers(),
                        ),
                        "404": _empty_response(
                            "No channel matches the id, or `ffmpeg` is not installed"
                        ),
                        "503": _empty_response("The transcoder produced no audio"),
                    },
                }
            },
            "/api/channels/{channel_id}/live.m4a": {
                "get": {
                    "tags": ["Channels"],
                    "summary": "Play the channel as a live-remuxed M4A stream",
                    "description": (
                        "One `ffmpeg` process per listener remuxes the "
                        "AAC stream losslessly into a fragmented MP4 "
                        "container, so the route needs `ffmpeg` on the server. "
                        "The output is chunked with no known length and no "
                        "byte ranges; ICY metadata is not offered because "
                        "interleaved metadata would corrupt the MP4 box "
                        "structure"
                    ),
                    "operationId": "getLiveM4a",
                    "parameters": [_channel_param()],
                    "responses": {
                        "200": _binary_response(
                            "audio/mp4",
                            "The losslessly remuxed M4A stream",
                        ),
                        "404": _empty_response(
                            "No channel matches the id, or `ffmpeg` is not installed"
                        ),
                        "503": _empty_response("The transcoder produced no audio"),
                    },
                }
            },
            "/api/channels/{channel_id}/{tail}": {
                "get": {
                    "tags": ["Channels"],
                    "summary": "Fetch one raw segment",
                    "description": (
                        "The segment path a playlist lists (like "
                        "`live/<guid>/<stream>/0001.aac`), possibly spanning "
                        "several path elements. The channel id in the url "
                        "is cosmetic: the tail alone names the segment, "
                        "whatever channel it carries"
                    ),
                    "operationId": "getSegment",
                    "parameters": [
                        _channel_param(),
                        _path_param(
                            "tail",
                            "Raw SXM segment path, the relative uri a playlist lists",
                        ),
                    ],
                    "responses": {
                        "200": _binary_response(
                            "audio/x-aac",
                            "The segment bytes exactly as SXM serves them; "
                            "HLS players decrypt them with the key from "
                            "`/key/{key_id}/`",
                        ),
                        "503": _empty_response("The segment does not resolve"),
                    },
                }
            },
            "/api/shows/": {
                "get": {
                    "tags": ["Shows"],
                    "summary": "Search shows, or list one channel's shows",
                    "operationId": "searchShows",
                    "parameters": [
                        _query_param("q", "Search query"),
                        _query_param(
                            "channel_id",
                            "Only return shows for this channel: name, url id "
                            "(`octane`), channel number, or GUID. On its own, "
                            "lists the channel's shows",
                        ),
                    ],
                    "responses": {
                        "200": _json_response(
                            "Matching shows",
                            {
                                "type": "array",
                                "items": {"$ref": "#/components/schemas/ShowPayload"},
                            },
                        ),
                        "400": _json_response(
                            "Neither `q` nor `channel_id` was given, or "
                            "`channel_id` matches no channel",
                            {
                                "type": "object",
                                "properties": {"error": {"type": "string"}},
                            },
                        ),
                        "503": _empty_response(
                            "SXM is unreachable or its catalog answered unusably"
                        ),
                    },
                }
            },
            "/api/shows/{show_id}/": {
                "get": {
                    "tags": ["Shows"],
                    "summary": "Describe one show along with its latest episodes",
                    "operationId": "getShow",
                    "parameters": [
                        _path_param("show_id", "Show GUID"),
                    ],
                    "responses": {
                        "200": _json_response(
                            "The show",
                            {"$ref": "#/components/schemas/ShowDetailPayload"},
                        ),
                        "404": _empty_response("No show matches the id"),
                        "503": _empty_response(
                            "SXM could not serve the show's episodes"
                        ),
                    },
                }
            },
            "/api/episodes/": {
                "get": {
                    "tags": ["Episodes"],
                    "summary": "Search episodes or list a show's or channel's episodes",
                    "operationId": "listEpisodes",
                    "parameters": [
                        _query_param("q", "Search query"),
                        _query_param("show_id", "Show GUID to list episodes for"),
                        _query_param(
                            "channel_id",
                            "Only return episodes for this channel: name, url "
                            "id (`octane`), channel number, or GUID. On its "
                            "own, lists the channel's episodes",
                        ),
                    ],
                    "responses": {
                        "200": _json_response(
                            "Matching tunable episodes",
                            {
                                "type": "array",
                                "items": {
                                    "$ref": "#/components/schemas/EpisodePayload"
                                },
                            },
                        ),
                        "400": _json_response(
                            "None of `q`, `show_id` or `channel_id` was given, "
                            "or `channel_id` matches no channel",
                            {
                                "type": "object",
                                "properties": {"error": {"type": "string"}},
                            },
                        ),
                        "503": _empty_response(
                            "SXM is unreachable or its catalog answered unusably"
                        ),
                    },
                }
            },
            "/api/episodes/{episode_id}/": {
                "get": {
                    "tags": ["Episodes"],
                    "summary": "Describe one episode",
                    "operationId": "getEpisode",
                    "parameters": [
                        _path_param("episode_id", "Episode GUID"),
                    ],
                    "responses": {
                        "200": _json_response(
                            "The episode",
                            {"$ref": "#/components/schemas/EpisodePayload"},
                        ),
                        "404": _empty_response("No episode matches the id"),
                    },
                }
            },
            "/api/episodes/{episode_id}/stream.m3u8": {
                "get": {
                    "tags": ["Episodes"],
                    "summary": "Play the episode's HLS playlist",
                    "operationId": "getEpisodePlaylist",
                    "parameters": [
                        _path_param("episode_id", "Episode GUID"),
                    ],
                    "responses": {
                        "200": _binary_response(
                            "application/x-mpegURL",
                            "The episode's VOD playlist with its key URIs "
                            "rewritten to the proxy's `/key/{key_id}/` route",
                        ),
                        "404": _empty_response("No episode matches the id"),
                        "503": _empty_response("The playlist does not resolve"),
                    },
                }
            },
            "/api/episodes/{episode_id}/stream.aac": {
                "get": {
                    "tags": ["Episodes"],
                    "summary": "Download or stream the episode as seekable AAC audio",
                    "description": (
                        "The episode's segments are sized from upstream with "
                        "small range probes (no full download or local copy) "
                        "and streamed one segment at a time with "
                        "`Content-Length` and single-range `Range` support, so "
                        "downloads show progress and players can seek. Requests "
                        "with `Icy-MetaData: 1` instead receive a chunked "
                        "stream with interleaved metadata blocks"
                    ),
                    "operationId": "getEpisodeAac",
                    "parameters": [
                        _path_param("episode_id", "Episode GUID"),
                        _icy_param(),
                        _range_param(),
                    ],
                    "responses": {
                        "200": _binary_response(
                            "audio/aac",
                            "The episode's decrypted AAC audio",
                            headers={
                                **_file_response_headers(),
                                **_icy_response_headers(),
                            },
                        ),
                        "206": _binary_response(
                            "audio/aac",
                            "The requested byte range of the episode's audio",
                            headers={
                                "Content-Range": {
                                    "description": "The byte span returned",
                                    "schema": {"type": "string"},
                                },
                                **_file_response_headers(),
                            },
                        ),
                        "404": _empty_response("No episode matches the id"),
                        "416": _empty_response(
                            "The requested byte range is outside the file"
                        ),
                        "503": _empty_response(
                            "The episode's audio could not be sized or fetched"
                        ),
                    },
                }
            },
            "/api/episodes/{episode_id}/stream.m4a": {
                "get": {
                    "tags": ["Episodes"],
                    "summary": "Download or stream the episode as M4A audio",
                    "description": (
                        "The episode's decrypted AAC audio is losslessly "
                        "remuxed into a fragmented MP4 (M4A) container with "
                        "`ffmpeg` and streamed progressively. The response "
                        "advertises an estimated `Content-Length` (a "
                        "deliberate upper bound, padded with a trailing "
                        "`free` box) so downloads show progress, but there "
                        "is no byte-range support. Needs `ffmpeg` on the "
                        "server. ICY metadata is not interleaved, because "
                        "metadata blocks would corrupt the MP4 box structure"
                    ),
                    "operationId": "getEpisodeM4a",
                    "parameters": [
                        _path_param("episode_id", "Episode GUID"),
                    ],
                    "responses": {
                        "200": _binary_response(
                            "audio/mp4",
                            "The episode's M4A audio",
                            headers={
                                "Content-Length": {
                                    "description": (
                                        "Estimated total length of the audio; "
                                        "an upper bound, padded to match"
                                    ),
                                    "schema": {"type": "string"},
                                },
                                "Content-Disposition": {
                                    "description": (
                                        "Suggested filename for saved downloads"
                                    ),
                                    "schema": {"type": "string"},
                                },
                            },
                        ),
                        "404": _empty_response(
                            "No episode matches the id, or `ffmpeg` is not installed"
                        ),
                        "503": _empty_response(
                            "The episode's audio could not be fetched or remuxed"
                        ),
                    },
                }
            },
            "/api/episodes/{episode_id}/stream.mp3": {
                "get": {
                    "tags": ["Episodes"],
                    "summary": "Stream the episode transcoded to MP3 audio",
                    "description": (
                        "The episode's decrypted AAC audio is transcoded to "
                        "MP3 on the fly with `ffmpeg` and streamed "
                        "progressively. The response advertises an estimated "
                        "`Content-Length` (a deliberate upper bound, padded "
                        "with a zero tail) so downloads show progress, but "
                        "there is no byte-range support. Needs `ffmpeg` on "
                        "the server; requests with `Icy-MetaData: 1` "
                        "interleave metadata blocks and fall back to chunked "
                        "encoding without a `Content-Length`"
                    ),
                    "operationId": "getEpisodeMp3",
                    "parameters": [
                        _path_param("episode_id", "Episode GUID"),
                        _icy_param(),
                    ],
                    "responses": {
                        "200": _binary_response(
                            "audio/mpeg",
                            "The episode's transcoded MP3 audio",
                            headers={
                                "Content-Length": {
                                    "description": (
                                        "Estimated total length of the audio; "
                                        "an upper bound, padded to match "
                                        "(absent when ICY metadata is "
                                        "interleaved)"
                                    ),
                                    "schema": {"type": "string"},
                                },
                                "Content-Disposition": {
                                    "description": (
                                        "Suggested filename for saved downloads"
                                    ),
                                    "schema": {"type": "string"},
                                },
                            },
                        ),
                        "404": _empty_response(
                            "No episode matches the id, or `ffmpeg` is not installed"
                        ),
                        "503": _empty_response(
                            "The episode's audio could not be fetched or transcoded"
                        ),
                    },
                }
            },
            "/api/episodes/{episode_id}/{tail}": {
                "get": {
                    "tags": ["Episodes"],
                    "summary": "Fetch one raw episode segment",
                    "operationId": "getEpisodeSegment",
                    "parameters": [
                        _path_param("episode_id", "Episode GUID"),
                        _path_param(
                            "tail",
                            "Relative segment filename the playlist lists",
                        ),
                    ],
                    "responses": {
                        "200": _binary_response(
                            "audio/x-aac",
                            "The segment bytes exactly as SXM serves them; "
                            "HLS players decrypt them with the key from "
                            "`/key/{key_id}/`",
                        ),
                        "503": _empty_response("The segment does not resolve"),
                    },
                }
            },
        },
        "components": _components(),
        "tags": [
            {"name": "Channels", "description": "Lineup, live metadata and streams"},
            {"name": "Shows", "description": "On-demand show search and detail"},
            {
                "name": "Episodes",
                "description": "On-demand episode browsing and playback",
            },
        ],
    }
