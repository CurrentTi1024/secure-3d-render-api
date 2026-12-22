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


def unavailable(response=None):
    retry = response.headers.get("Retry-After", "") if response is not None else ""
    if retry.isascii() and retry.isdecimal() and len(retry) <= 4:
        return HTTPException(503, "Rendering capacity is busy.", headers={"Retry-After": retry})
    return HTTPException(503, "The rendering service is temporarily unavailable.")


def error_payload(code, message):
    if code == 422:
        if message.startswith("URDF · ") and len(message) <= 512:
            return HTTPException(422, message)
        if message == "No surface":
            return HTTPException(422, "No surface selected. Try again.")
        return HTTPException(422, "Unsupported model or scene.")
    return invalid_render()


class PostRenderClient:
    """The caller supplies a private, configured HTTP client and owns its lifecycle."""

    def __init__(self, client: httpx.Client, *, origin: str, token: str):
        url = httpx.URL(origin)
        if (
            url.scheme not in {"https", "http"} or not url.host
            or url.path not in {"", "/"} or url.query or url.fragment
            or url.username or url.password or not token.isascii() or len(token) < 24
        ):
            raise ValueError("Invalid Render origin or worker token.")
        self._client = client
        self._origin = str(url).rstrip("/")
        self._auth = {"Authorization": "Bearer " + token}

    def call(self, action, files=None, **options):
        if action not in _ACTIONS:
            raise ValueError("Unknown Render action.")
        if files and sum(map(len, files.values())) > 64 * 1024**2:
            raise HTTPException(413, "The scene exceeds 64 MiB.")
        url = self._origin + "/api/render/v1/" + action
        try:
            if files:
                result = self._client.post(
                    url, headers=self._auth, follow_redirects=False,
                    data=None if action in {"urdf", "rig"} else {"options": json.dumps(options)},
                    files={key: ("part.glb", value) for key, value in files.items()},
                )
            else:
                result = self._client.post(
                    url, headers=self._auth, json=options, follow_redirects=False,
                )
        except httpx.HTTPError:
            raise unavailable() from None
        if result.status_code == 413:
            raise HTTPException(413, "The scene exceeds the rendering input limit.")
        if result.status_code == 503:
            raise unavailable(result)
        if result.status_code != 200:
            raise unavailable()
        if action in BINARY_ACTIONS and media_type(result) != "application/json":
            return validate_binary(result, strict=True)
        if media_type(result) != "application/json":
            raise invalid_render()
        try:
            body = result.json()
        except ValueError:
            raise invalid_render() from None
        if (
            not isinstance(body, dict) or set(body) != {"code", "message", "data"}
            or type(body["code"]) is not int or not isinstance(body["message"], str)
        ):
            raise invalid_render()
        if body["code"]:
            if body["data"] is not None or not body["message"]:
                raise invalid_render()
            raise error_payload(body["code"], body["message"])
        if action in BINARY_ACTIONS:
            raise invalid_render()
        if action == "health" and (
            not isinstance(body["data"], dict) or body["data"].get("ready") is not True
            or not isinstance(body["data"].get("backend"), str)
        ):
            raise invalid_render()
        return validate_render_data(action, body["data"])
