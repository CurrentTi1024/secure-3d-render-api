"""Use the synchronous private Render POST contract for normalized catalog imports."""

import base64
import binascii
import io
import json
import struct

from anyio import CapacityLimiter, to_thread
from fastapi import HTTPException
from PIL import Image

from workshop_api.preview_views import PREVIEW_VIEWS
from workshop_api.render_client_v1 import PostRenderClient
from workshop_api.render_response import invalid_render, valid_number, validate_render_data
from workshop_api.robot_library_upload import (
    MAX_UPLOAD,
    MAX_VIEW,
    VIEWS,
    InvalidRobotUpload,
    ValidatedRobot,
)

_PNG = b"\x89PNG\r\n\x1a\n"
_VIEW_SIZE = (512, 360)
_MAX_RIG = 256 * 1024
_MAX_ELEMENTS = 1024
_SEVENZIP = b"7z\xbc\xaf\x27\x1c"
_ALIAS = "catalog_model"
_NODE = {"id": _ALIAS, "asset": _ALIAS, "position": [0, 0, 0], "rotation": [0, 0, 0]}


def _detect(source):
    if not isinstance(source, bytes) or not 0 < len(source) <= MAX_UPLOAD:
        raise InvalidRobotUpload("The model file is empty or exceeds 32 MiB.")
    if source.startswith(b"glTF"):
        if len(source) < 20 or struct.unpack_from("<II", source, 4) != (2, len(source)):
            raise InvalidRobotUpload("The GLB header or declared size is invalid.")
        return "glb"
    if source.startswith(_SEVENZIP):
        return "7z"
    if source.startswith(b"PK\x03\x04"):
        return "zip"
    if len(source) <= 2 * 1024**2 and source.removeprefix(b"\xef\xbb\xbf").lstrip().startswith(
        b"<"
    ):
        return "urdf"
    raise InvalidRobotUpload("Use GLB, URDF, ZIP or 7z model data.")


def _rig(raw):
    if set(raw) != {"links", "controls"} or not all(
        isinstance(raw[key], list) and len(raw[key]) <= _MAX_ELEMENTS for key in raw
    ):
        raise invalid_render()

    def name(value):
        return (
            isinstance(value, str)
            and 0 < len(value) <= 255
            and not any(ord(char) < 32 or ord(char) == 127 for char in value)
        )

    links = raw["links"]
    if not links or not all(name(link) for link in links) or len(links) != len(set(links)):
        raise invalid_render()
    seen = set()
    for control in raw["controls"]:
        if (
            not isinstance(control, dict)
            or set(control) != {"name", "type", "lower", "upper", "default"}
            or not name(control["name"])
            or control["name"] in seen
            or control["type"] not in ("revolute", "continuous", "prismatic")
            or not all(valid_number(control[key]) for key in ("lower", "upper", "default"))
            or not control["lower"] <= control["default"] <= control["upper"]
        ):
            raise invalid_render()
        seen.add(control["name"])
    return raw


def verify_catalog_png(data: bytes):
    """Verify bounded, nonempty, single-frame native catalog PNG bytes."""
    if not 24 <= len(data) <= MAX_VIEW or not data.startswith(_PNG):
        raise ValueError("Invalid catalog preview PNG.")
    try:
        with Image.open(io.BytesIO(data), formats=["PNG"]) as image:
            if image.size not in (_VIEW_SIZE, (768, 540)) or image.n_frames != 1:
                raise ValueError("Invalid catalog preview dimensions or frame count.")
            image.verify()
        with Image.open(io.BytesIO(data), formats=["PNG"]) as image:
            image.load()
            if image.mode != "RGBA" or image.getchannel("A").getextrema()[1] == 0:
                raise ValueError("The catalog preview has no visible content.")
    except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError("Invalid catalog preview PNG.") from exc


def _view_png(encoded):
    if not isinstance(encoded, str) or len(encoded) > ((MAX_VIEW + 2) // 3) * 4:
        raise invalid_render()
    try:
        data = base64.b64decode(encoded, validate=True)
        verify_catalog_png(data)
        return data
    except (binascii.Error, ValueError):
        raise invalid_render() from None


class RenderRobotUploadValidator:
    """Bound blocking HTTP and image work; use only a fixed trusted Render origin/client."""

    def __init__(
        self,
        client: PostRenderClient,
        *,
        concurrent: int = 2,
        display_proxy: bool = False,
        seven_views: bool = False,
    ):
        if type(concurrent) is not int or not 1 <= concurrent <= 4:
            raise ValueError("Robot upload concurrency must be between 1 and 4.")
        self.client = client
        self.display_proxy = display_proxy
        self.view_names = PREVIEW_VIEWS if seven_views else VIEWS
        self.preview_action = "preview-views" if seven_views else "preview-six"
        self.capacity = CapacityLimiter(concurrent)

    async def validate(
        self, upload: bytes, *, cache_scope: str | None = None, catalog_quality: bool = False
    ) -> ValidatedRobot:
        return await to_thread.run_sync(
            self._validate, upload, cache_scope, catalog_quality, limiter=self.capacity
        )

    def _validate(
        self, upload: bytes, cache_scope: str | None = None, catalog_quality: bool = False
    ) -> ValidatedRobot:
        fmt = _detect(upload)
        try:
            if fmt == "glb":
                rendered, rig = upload, None
            else:
                # Render unpacks and validates bounded dependencies; no external fetch
                # or user path/filename is sent. Keep original through rig previews.
                rendered = self.client.call("urdf", {"file": upload})
                rig = _rig(self.client.call("rig", {"file": upload}))
            options = {"nodes": [_NODE]}
            if catalog_quality and self.preview_action == "preview-views":
                options["catalogQuality"] = True
            if rig is not None:
                options["rigs"] = [_ALIAS]
            if self.display_proxy:
                options["interactionProxy"] = True
                if cache_scope is not None:
                    options["cacheScope"] = cache_scope
                six = self.client.call(self.preview_action, {_ALIAS: upload}, **options)
                validate_render_data(self.preview_action, six, interaction_proxy=True)
                # New display prepass bounds are measured using original geometry;
                # this allows a bounded dense static GLB without exact inspect/export.
                dims = six.get("dimensionsMm")
                if not isinstance(dims, list):
                    raise invalid_render()
            else:
                info = self.client.call("inspect", {_ALIAS: rendered})
                dims = info["dimensions"]
                six = self.client.call(self.preview_action, {_ALIAS: upload}, **options)
            if len(dims) != 3 or not all(valid_number(value) and value > 0 for value in dims):
                raise invalid_render()
        except HTTPException as exc:
            if exc.status_code == 422:
                raise InvalidRobotUpload(exc.detail) from None
            raise
        encoded = six["views"]
        if set(encoded) != set(self.view_names):
            raise invalid_render()
        previews = {name: _view_png(encoded[name]) for name in self.view_names}
        display = {}
        if self.display_proxy:
            keys = {"approximate", "originalTriangles", "renderedTriangles"}
            if not keys.issubset(six):
                raise invalid_render()
            display = {key: six[key] for key in keys}
        metadata = json.dumps(
            {
                "format": fmt,
                "dimensions_mm": dims,
                "rig": rig,
                "render_model": None if fmt == "glb" else "render.glb",
                **display,
            },
            ensure_ascii=True,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("ascii")
        if len(metadata) > _MAX_RIG:
            raise invalid_render()
        return ValidatedRobot(
            fmt, previews, render_glb=rendered if fmt != "glb" else None, metadata_json=metadata
        )
