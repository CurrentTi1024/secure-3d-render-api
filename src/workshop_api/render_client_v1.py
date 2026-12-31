"""Staged, opt-in API client for the private synchronous Render HTTP contract."""

import json
import math
import random
from contextlib import contextmanager
from contextvars import ContextVar
from threading import BoundedSemaphore
from time import monotonic, sleep

import anyio
import httpx
from anyio import from_thread
from fastapi import HTTPException

from .internal_auth import validate_key
from .render_request import verified_render_parts
from .render_response import (
    BINARY_ACTIONS,
    invalid_render,
    media_type,
    validate_binary,
    validate_render_data,
)

_ACTIONS = (
    frozenset({"frame", "preview-six", "preview-views", "inspect", "rig", "health", "lod-build"})
    | BINARY_ACTIONS
)
_MIB = 1024**2
_BINARY_LIMIT = 32 * _MIB  # Render's GLB export/validation limit.
_JSON_LIMIT = {
    "frame": 5 * _MIB,  # Legacy private frame, without V2.4 selection layers.
    "preview-six": 8 * _MIB,  # Set of 512x360 PNGs plus base64.
    "preview-views": 8 * _MIB,  # Seven real 512x360 PNGs plus base64.
    "lod-build": 34 * _MIB,  # <=24 MiB proxy + bounded metadata, Base64 JSON.
    "inspect": 43 * _MIB,  # Optional <=32 MiB interaction proxy, base64-encoded.
    "rig": 8 * _MIB,  # Bounded URDF links, joints and identifiers.
    "health": 16 * 1024,
}
_CANONICAL_FRAME_LIMIT = 12 * _MIB  # Bounded PNG plus selection layers and metadata.
_ERROR_LIMIT = 16 * 1024
render_deadline: ContextVar[float | None] = ContextVar("render_deadline", default=None)
# Only foreground editor operations opt into bounded private admission retries.
# The public mutation itself is never retried; these private calls are pure compute.
render_foreground: ContextVar[bool] = ContextVar("render_foreground", default=False)
_BUSY_DELAYS = (1.0, 1.5, 2.0)


def _body_target(response, limit):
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
    return target, expected


def _bounded_body(response, limit):
    target, expected = _body_target(response, limit)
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


_INTEGRITY_RETRY_ACTIONS = frozenset(
    {"frame", "preview-six", "preview-views", "inspect", "rig", "resize", "export", "urdf"}
)
_INTEGRITY_DELAY = 1.0
_MIN_RETRY_BUDGET = 0.25


def _unique_json_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate private response field.")
    return result


def _precompute_integrity_rejection(response):
    """Only the explicit, authenticated private Render rejection can be retried."""
    if (
        response.status_code != 503
        or response.headers.get_list("x-render-reject-reason") != ["asset-integrity"]
        or response.headers.get_list("retry-after") != ["1"]
        or media_type(response) != "application/json"
    ):
        return False
    try:
        body = json.loads(
            _bounded_body(response, _ERROR_LIMIT), object_pairs_hook=_unique_json_object
        )
    except (HTTPException, httpx.HTTPError, ValueError, RecursionError):
        return False
    return (
        isinstance(body, dict)
        and set(body) == {"code", "message", "data"}
        and type(body["code"]) is int
        and body["code"] == 503
        and body["message"] == "Asset transfer integrity check failed"
        and body["data"] is None
    )


def _precompute_busy_rejection(response):
    """Recognize only the Render worker's explicit pre-compute capacity rejection."""
    if (
        response.status_code != 503
        or response.headers.get_list("retry-after") != ["1"]
        or response.headers.get_list("x-render-reject-reason")
        or media_type(response) != "application/json"
    ):
        return False
    try:
        body = json.loads(
            _bounded_body(response, _ERROR_LIMIT), object_pairs_hook=_unique_json_object
        )
    except (HTTPException, httpx.HTTPError, ValueError, RecursionError):
        return False
    return (
        isinstance(body, dict)
        and set(body) == {"code", "message", "data"}
        and type(body["code"]) is int
        and body["code"] == 503
        and body["message"] == "Render worker busy"
        and body["data"] is None
    )


def _check_retry_cancelled():
    # Production V2.4 uses AnyIO worker threads. Cooperatively stop before
    # a new native request if the caller's active cancel scope was cancelled.
    try:
        from_thread.check_cancelled()
    except RuntimeError:
        # Direct synchronous integrations or asyncio.to_thread do not have
        # an AnyIO token. Existing admission ownership still remains held.
        pass


def _retry_deadline(original, started):
    # HTTPX has per-phase/inactivity limits, not a hard wall-clock deadline.
    # Do not admit an extra attempt without both finite read/write budgets.
    values = (original.read, original.write)
    if any(v is None or not math.isfinite(v) or v <= 0 for v in values):
        return None
    return started + min(values)


def _residual_timeout(original, remaining):
    def clamp(value):
        return remaining if value is None else min(value, remaining)

    return httpx.Timeout(
        connect=clamp(original.connect),
        pool=clamp(original.pool),
        read=clamp(original.read),
        write=clamp(original.write),
    )


def unavailable(response=None):
    values = response.headers.get_list("Retry-After") if response is not None else []
    retry = values[0] if len(values) == 1 else ""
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
            "Scene texture pixel budget exceeded",
            "Scene vertex or visual budget exceeded",
            "GLB texture budget exceeded",
            "GLB requires an extension without a supported preview decoder.",
            "GLB extension data or its fallback geometry is invalid.",
            "GLB decoded preview exceeds the safe rendering resource budget.",
            "GLB exact resize would discard original material data.",
            "GLB is not a complete binary glTF 2.0 model.",
            "GLB uses unsupported extensions; export an uncompressed static GLB with standard materials.",
            "GLB has external resources; embed buffers and PNG/JPEG textures.",
            "GLB uses animation, skinning, morph targets or sparse accessors; export a static mesh.",
            "GLB contains unsupported geometry; export triangulated surface meshes.",
            "Original scene exceeds display capacity; isolate a subset",
            "Protected model minimum exceeds display capacity; isolate a subset",
            "Topology-preserving display reduction could not reach its safe budget",
            "Display proxy would change model bounds beyond tolerance",
            "Display proxy sampled surface drift exceeds tolerance",
            "Display model bounds changed beyond tolerance",
            "Display triangle budget exceeded",
            "Derived GLB exceeds 32 MiB limit",
            "Display proxy cannot be used for pick, measurement or export",
            "Display LOD rebuild required",
            "Invalid display LOD metadata",
        }:
            return HTTPException(422, message)
        if message == "No surface":
            return RenderPickMiss()
        return HTTPException(422, "Unsupported model or scene.")
    return invalid_render()


class PostRenderClient:
    """The caller supplies a private, configured HTTP client and owns its lifecycle."""

    def __init__(
        self, client: httpx.Client, *, origin: str, token: str, canonical: bool = False,
        strict: bool = False, hard_deadline: bool = False, io_slots: int = 2,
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
        ):
            raise ValueError("Invalid Render origin or API key.")
        validate_key(token, name="WORKSHOP_INTERNAL_API_KEY")
        self._client = client
        self._origin = str(url).rstrip("/")
        self._canonical = canonical
        self.strict = strict
        self._hard_deadline = hard_deadline
        self._slots = BoundedSemaphore(io_slots)
        if hard_deadline and not _retry_deadline(client.timeout, 0):
            raise ValueError("Render requires finite read and write deadlines.")
        self._headers = {"X-API-Key": token, "Accept-Encoding": "identity"}

    def surface_cut(self, action, raw, **options):
        """No retry; reuse the same hard deadline and shared private IO admission."""
        if not self._canonical:
            raise ValueError("Surface cutting requires the canonical private Render endpoint.")
        from .platform.surface_cut_transport import call_surface_cut

        started = monotonic()
        deadline = started + 60
        outer = render_deadline.get()
        if outer is not None:
            deadline = min(deadline, outer)
        remaining = min(3, deadline - monotonic())
        if remaining <= 0 or not self._slots.acquire(timeout=remaining):
            raise unavailable()
        try:
            def stream(url, request_body):
                return self._request("POST", url, request_body, action=action,
                                     eligible=False, deadline=deadline)

            value = call_surface_cut(self._client, self._origin, self._headers,
                                     action, raw, options, stream=stream)
            if self._hard_deadline and monotonic() > deadline:
                raise unavailable()
            return value
        finally:
            self._slots.release()

    @contextmanager
    def _stream_with_integrity_retry(self, method, url, request_body, *, eligible):
        started = monotonic()
        args = {
            "headers": self._headers,
            "follow_redirects": False,
            **request_body,
        }
        with self._client.stream(method, url, **args) as first:
            if not eligible or not _precompute_integrity_rejection(first):
                yield first
                return
            deadline = _retry_deadline(self._client.timeout, started)
            if (
                deadline is None
                or deadline - monotonic() <= _INTEGRITY_DELAY + _MIN_RETRY_BUDGET
            ):
                yield first
                return

        # Receiver disposed the first rejected request before compute. Closing
        # the response also releases its connection before the one permitted retry.
        _check_retry_cancelled()
        sleep(_INTEGRITY_DELAY)
        _check_retry_cancelled()
        remaining = deadline - monotonic()
        if remaining < _MIN_RETRY_BUDGET:
            yield first
            return
        # New multipart framing, same options and immutable original asset bytes.
        # Never retry this second response regardless of its status.
        with self._client.stream(
            method, url, **args, timeout=_residual_timeout(self._client.timeout, remaining)
        ) as second:
            yield second

    async def _read_async(self, response, action):
        kind = media_type(response)
        if action in {"surface-cut-capability", "surface-cut-source", "surface-cut-preview", "surface-cut-derive"}:
            # Only the surface source/preview PNGs (5MiB JSON) or derived private GLB
            # requires custom response sizing. Error-422 envelopes are also
            # meaningful to the cut contract. No status is retried.
            if response.status_code not in (200, 422):
                return httpx.Response(response.status_code, headers=response.headers, content=b"")
            if response.status_code == 200 and action == "surface-cut-derive" and kind == "model/gltf-binary":
                limit = _BINARY_LIMIT
            elif kind == "application/json":
                limit = 5 * _MIB if response.status_code == 200 and action in ("surface-cut-preview", "surface-cut-source") else _ERROR_LIMIT
            else:
                raise invalid_render()
        elif response.status_code == 503:
            if ((response.headers.get_list("x-render-reject-reason") != ["asset-integrity"]
                    and not render_foreground.get())
                    or response.headers.get_list("retry-after") != ["1"]
                    or kind != "application/json"):
                return httpx.Response(503, headers=response.headers, content=b"")
            limit = _ERROR_LIMIT
        elif response.status_code != 200:
            return httpx.Response(response.status_code, headers=response.headers, content=b"")
        elif action in BINARY_ACTIONS and kind == "model/gltf-binary":
            limit = _BINARY_LIMIT
        elif kind == "application/json":
            limit = _CANONICAL_FRAME_LIMIT if action == "frame" else _JSON_LIMIT.get(action, _ERROR_LIMIT)
        else:
            raise invalid_render()
        target, expected = _body_target(response, limit)
        body = bytearray()
        async for chunk in response.aiter_raw():
            if len(chunk) > target - len(body):
                raise invalid_render()
            body.extend(chunk)
        if not body or (expected is not None and len(body) != expected):
            raise invalid_render()
        return httpx.Response(response.status_code, headers=response.headers, content=bytes(body))

    async def _hard_request(self, method, url, request_body, action, eligible, deadline):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise unavailable()
        try:
            # Per-call client belongs to this worker thread's event loop. A shared
            # AsyncClient would leak sockets across distinct asyncio.run loops.
            with anyio.fail_after(remaining):
                async with httpx.AsyncClient(trust_env=False, follow_redirects=False,
                                             timeout=_residual_timeout(self._client.timeout, remaining)) as native:
                    integrity_used = False
                    busy_index = 0
                    foreground = (
                        self._canonical and render_foreground.get()
                        and action in _INTEGRITY_RETRY_ACTIONS
                    )
                    while True:
                        residual = deadline - monotonic()
                        if residual <= 0:
                            raise unavailable()
                        async with native.stream(
                            method, url, headers=self._headers, **request_body,
                            timeout=_residual_timeout(self._client.timeout, residual),
                        ) as response:
                            try:
                                current = await self._read_async(response, action)
                            except HTTPException:
                                if response.status_code != 503:
                                    raise
                                raise unavailable(response) from None
                        if eligible and not integrity_used and not busy_index and _precompute_integrity_rejection(current):
                            delay = _INTEGRITY_DELAY
                            integrity_used = True
                        elif foreground and not integrity_used and busy_index < len(_BUSY_DELAYS) and _precompute_busy_rejection(current):
                            delay = _BUSY_DELAYS[busy_index] + random.uniform(0.0, 0.25)
                            busy_index += 1
                        else:
                            return current
                        if deadline - monotonic() <= delay + _MIN_RETRY_BUDGET:
                            return current
                        # Only repeat an explicit pre-compute refusal, not a timeout,
                        # transport error, arbitrary 503, or any post-compute outcome.
                        await anyio.sleep(delay)
                        if deadline - monotonic() <= _MIN_RETRY_BUDGET:
                            return current
        except TimeoutError:
            raise unavailable() from None

    @contextmanager
    def _request(self, method, url, body, *, action, eligible, deadline):
        if self._hard_deadline:
            response = anyio.run(self._hard_request, method, url, body, action, eligible, deadline)
            try:
                yield response
            finally:
                response.close()
        else:
            with self._stream_with_integrity_retry(method, url, body, eligible=eligible) as response:
                yield response

    def call(self, action, files=None, *, allow_integrity_retry=True, **options):
        started = monotonic()
        deadline = _retry_deadline(self._client.timeout, started)
        outer = render_deadline.get()
        if outer is not None:
            deadline = outer if self._hard_deadline else (outer if deadline is None else min(deadline, outer))
        elif self._hard_deadline:
            deadline = started + 60
        remaining = 3 if deadline is None else min(3, deadline - monotonic())
        if remaining <= 0 or not self._slots.acquire(timeout=remaining):
            raise unavailable()
        try:
            value = self._call(action, files, allow_integrity_retry=allow_integrity_retry,
                               deadline=deadline, **options)
            if self._hard_deadline and monotonic() > deadline:
                raise unavailable()
            return value
        finally:
            self._slots.release()

    def _call(self, action, files=None, *, allow_integrity_retry=True, deadline=None, **options):
        if action not in _ACTIONS:
            raise ValueError("Unknown Render action.")
        url = (
            self._origin
            + "/api/render/v1/"
            + action
        )
        method = "POST"
        if self._canonical and action == "health":
            url = self._origin + "/health/ready"
            method = "GET"
        try:
            encoded = json.dumps(options, ensure_ascii=False, allow_nan=False)
            if len(encoded.encode("utf-8")) > 256 * 1024:
                raise ValueError
        except (TypeError, ValueError, UnicodeError, RecursionError):
            raise HTTPException(422, "Invalid rendering input.") from None
        request_body = (
            {
                "data": None if action in {"urdf", "rig"} else {"options": encoded},
                "files": verified_render_parts(files),
            }
            if files
            else {"json": options}
        )
        try:
            with self._request(
                method,
                url,
                {} if method == "GET" else request_body,
                action=action, deadline=deadline,
                eligible=(
                    allow_integrity_retry is True
                    and self._canonical
                    and bool(files)
                    and action in _INTEGRITY_RETRY_ACTIONS
                ),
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
                        strict=True, structural=self.strict,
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
            body = json.loads(raw, object_pairs_hook=_unique_json_object)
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
        if action in BINARY_ACTIONS or self.strict and body["message"] != "OK":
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
                options.get("interactionProxy") is True
                and action in {"frame", "preview-six", "preview-views", "inspect"}
            ),
            strict=self.strict, point_count=len(options.get("points", [])), options=options,
        )
