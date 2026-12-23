"""Staged, opt-in API client for the private synchronous Render HTTP contract."""

import json

import httpx
from fastapi import HTTPException

from .render_response import (
    BINARY_ACTIONS,
    invalid_render,
    media_type,
    validate_binary,
    validate_render_data,
)

_ACTIONS = frozenset({"frame", "preview-six", "inspect", "rig", "health"}) | BINARY_ACTIONS
_MIB = 1024**2
_BINARY_LIMIT = 32 * _MIB  # Render's GLB export/validation limit.
_JSON_LIMIT = {
    "frame": 5 * _MIB,  # Legacy private frame, without V2.3 selection layers.
    "preview-six": 8 * _MIB,  # Set of 512x360 PNGs plus base64.
    "inspect": 43 * _MIB,  # Optional <=32 MiB interaction proxy, base64-encoded.
    "rig": 8 * _MIB,  # Bounded URDF links, joints and identifiers.
    "health": 16 * 1024,
}
_CANONICAL_FRAME_LIMIT = 12 * _MIB  # Bounded PNG plus selection layers and metadata.
_ERROR_LIMIT = 16 * 1024


def _bounded_body(response, limit):
    encoding = response.headers.get_list("content-encoding")
    # The private Render protocol uses identity encoding. Reject unexpected encodings
    # before invoking any HTTPX decoder that could inflate one chunk past our budget.
    if encoding and [value.lower() for value in encoding] != ["identity"]:
        raise invalid_render()

    lengths = response.headers.get_list("content-length")
    expected = None
    if lengths:
        if (
            len(lengths) != 1
            or response.headers.get_list("transfer-encoding")
            or not lengths[0].isascii()
            or not lengths[0].isdecimal()
            or len(lengths[0]) > 9
        ):
            raise invalid_render()
        expected = int(lengths[0])
        if not 0 < expected <= limit:
            raise invalid_render()

    target = expected if expected is not None else limit
    body = bytearray()
    # Mock transports can return an already-buffered response. Production uses the
    # stream path and the caller's HTTP client must not have body-reading hooks.
    for chunk in response.iter_bytes():
        if len(chunk) > target - len(body):
            raise invalid_render()
        body.extend(chunk)
    if not body or (expected is not None and len(body) != expected):
        raise invalid_render()
    return body


def unavailable(response=None):
    retry = response.headers.get("Retry-After", "") if response is not None else ""
    if retry.isascii() and retry.isdecimal() and len(retry) <= 4:
        return HTTPException(503, "Rendering capacity is busy.", headers={"Retry-After": retry})
    return HTTPException(503, "The rendering service is temporarily unavailable.")


class RenderPickMiss(HTTPException):
    """Explicit private Render NoSurface; not a general input error."""

    def __init__(self):
        super().__init__(422, "No surface selected. Try again.")


def error_payload(code, message):
    if code == 422:
        if message.startswith("URDF · ") and len(message) <= 512:
            return HTTPException(422, message)
        if message in {
            "Scene triangle budget exceeded",
            "Triangle budget exceeded",
            "Original scene exceeds display capacity; isolate a subset",
            "Protected model minimum exceeds display capacity; isolate a subset",
            "Topology-preserving display reduction could not reach its safe budget",
            "Display proxy would change model bounds beyond tolerance",
            "Display proxy sampled surface drift exceeds tolerance",
            "Display model bounds changed beyond tolerance",
            "Display triangle budget exceeded",
            "Derived GLB exceeds 32 MiB limit",
            "Display proxy cannot be used for pick, measurement or export",
        }:
            return HTTPException(422, message)
        if message == "No surface":
            return RenderPickMiss()
        return HTTPException(422, "Unsupported model or scene.")
    return invalid_render()


class PostRenderClient:
    """The caller supplies a private, configured HTTP client and owns its lifecycle."""

    def __init__(
        self, client: httpx.Client, *, origin: str, token: str, canonical: bool = False
    ):
        url = httpx.URL(origin)
        if (
            url.scheme not in {"https", "http"}
            or not url.host
            or url.path not in {"", "/"}
            or url.query
            or url.fragment
            or url.username
            or url.password
            or not token.isascii()
            or len(token) < 24
        ):
            raise ValueError("Invalid Render origin or worker token.")
        self._client = client
        self._origin = str(url).rstrip("/")
        self._canonical = canonical
        self._headers = {"Authorization": "Bearer " + token, "Accept-Encoding": "identity"}

    def surface_cut(self, action, raw, **options):
        """The experimental editor uses a separate tightly checked private contract."""
        if not self._canonical:
            raise ValueError("Surface cutting requires the canonical private Render endpoint.")
        from .v23_platform.surface_cut_transport import call_surface_cut

        return call_surface_cut(self._client, self._origin, self._headers, action, raw, options)

    def call(self, action, files=None, **options):
        if action not in _ACTIONS:
            raise ValueError("Unknown Render action.")
        if files and sum(map(len, files.values())) > 64 * 1024**2:
            raise HTTPException(413, "The scene exceeds 64 MiB.")
        url = (
            self._origin
            + ("/api/v1/render/" if self._canonical else "/api/render/v1/")
            + action
        )
        method = "POST"
        if self._canonical and action == "health":
            url = self._origin + "/health"
            method = "GET"
        request_body = (
            {
                "data": None if action in {"urdf", "rig"} else {"options": json.dumps(options)},
                "files": {key: ("part.glb", value) for key, value in files.items()},
            }
            if files
            else {"json": options}
        )
        try:
            with self._client.stream(
                method,
                url,
                headers=self._headers,
                follow_redirects=False,
                **({} if method == "GET" else request_body),
            ) as response:
                if response.status_code == 413:
                    raise HTTPException(413, "The scene exceeds the rendering input limit.")
                if response.status_code == 503:
                    raise unavailable(response)
                if response.status_code != 200:
                    raise unavailable()
                kind = media_type(response)
                if action in BINARY_ACTIONS and kind == "model/gltf-binary":
                    raw = bytes(_bounded_body(response, _BINARY_LIMIT))
                    return validate_binary(
                        httpx.Response(
                            200,
                            content=raw,
                            headers={"Content-Type": kind},
                        ),
                        strict=True,
                    )
                if kind != "application/json":
                    raise invalid_render()
                limit = (
                    _CANONICAL_FRAME_LIMIT
                    if self._canonical and action == "frame"
                    else _JSON_LIMIT.get(action, _ERROR_LIMIT)
                )
                raw = _bounded_body(response, limit)
        except httpx.HTTPError:
            raise unavailable() from None
        try:
            body = json.loads(raw)
        except (ValueError, RecursionError):
            raise invalid_render() from None
        if (
            not isinstance(body, dict)
            or set(body) != {"code", "message", "data"}
            or type(body["code"]) is not int
            or not isinstance(body["message"], str)
        ):
            raise invalid_render()
        if body["code"]:
            if body["data"] is not None or not body["message"]:
                raise invalid_render()
            raise error_payload(body["code"], body["message"])
        if action in BINARY_ACTIONS:
            raise invalid_render()
        if action == "health" and (
            not isinstance(body["data"], dict)
            or body["data"].get("ready") is not True
            or not isinstance(body["data"].get("backend"), str)
        ):
            raise invalid_render()
        return validate_render_data(
            action,
            body["data"],
            interaction_proxy=(
                options.get("interactionProxy") is True and action in {"frame", "preview-six"}
            ),
        )
