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
under `/api/channels/`. The AES-128 key route is left out because it stays
unprefixed at `/key/{id}/`, outside the `/api/` namespace; the docs' own
routes (`DOCS_URL`, `OPENAPI_URL`) are left out because a document does
not need to catalog itself.

The spec is served at `OPENAPI_URL` and browsable through Swagger UI at
`DOCS_URL` (the UI's assets load from the unpkg CDN, so the page needs
internet access — so do the streams it documents).
"""

from typing import Any, Dict, Optional

from sxm.models import XMChannel

from .payloads import NowPlayingPayload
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


def _path_param(name: str, description: str) -> Dict[str, Any]:
    """Builds one required string path parameter"""

    return {
        "name": name,
        "in": "path",
        "required": True,
        "description": description,
        "schema": {"type": "string"},
    }


def _channel_param() -> Dict[str, Any]:
    return _path_param(
        "channel_id",
        "Channel name, url id (`octane`), channel number, or GUID",
    )


def _icy_param() -> Dict[str, Any]:
    """Builds the opt-in `Icy-MetaData` request header parameter"""

    return {
        "name": "Icy-MetaData",
        "in": "header",
        "required": False,
        "description": "Send `1` to interleave icecast metadata blocks into the audio",
        "schema": {"type": "string", "enum": ["1"]},
    }


def _icy_response_headers() -> Dict[str, Any]:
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


def _json_response(description: str, schema: Dict[str, Any]) -> Dict[str, Any]:
    """Builds an `application/json` response"""

    return {
        "description": description,
        "content": {"application/json": {"schema": schema}},
    }


def _binary_response(
    content_type: str, description: str, headers: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """Builds a non-JSON response whose body is raw bytes or text"""

    response: Dict[str, Any] = {
        "description": description,
        "content": {content_type: {"schema": {"type": "string", "format": "binary"}}},
    }
    if headers is not None:
        response["headers"] = headers
    return response


def _empty_response(description: str) -> Dict[str, Any]:
    """Builds a response that carries no body"""

    return {"description": description}


def _is_null_schema(node: Any) -> bool:
    """True for the `{"type": "null"}` branch pydantic emits for optionals"""

    return isinstance(node, dict) and node.get("type") == "null"


def _to_openapi_30(node: Any) -> Any:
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


def _components() -> Dict[str, Any]:
    """
    Builds the schema components out of the shared pydantic payload models

    Each model exports its own JSON schema (nested models included, their
    `$ref`s rewritten to point into `components/schemas`), so what the
    spec promises is what the payloads serialize.
    """

    schemas: Dict[str, Any] = {}
    for model in (XMChannel, NowPlayingPayload):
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


def build_openapi_spec() -> Dict[str, Any]:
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
                    "tags": ["Streams"],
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
                    "tags": ["Streams"],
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
                    "tags": ["Streams"],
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
            "/api/channels/{channel_id}/{tail}": {
                "get": {
                    "tags": ["Streams"],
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
        },
        "components": _components(),
        "tags": [
            {"name": "Channels", "description": "Lineup and live metadata"},
            {
                "name": "Streams",
                "description": "HLS, continuous audio and segments",
            },
        ],
    }
