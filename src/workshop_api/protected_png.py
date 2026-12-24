"""Validate protected PNG transport without confusing provider and Render formats."""

from __future__ import annotations

import io
import zlib

from PIL import Image

SIGNATURE = b"\x89PNG\r\n\x1a\n"
MAX_PROVIDER_PNG = 8 * 1024**2


def validate_png_container(raw: bytes, *, limit: int = MAX_PROVIDER_PNG) -> None:
    """Exact PNG end-of-stream, all chunk CRCs, no animated or trailing payload."""
    if (
        type(raw) is not bytes
        or not 45 <= len(raw) <= limit
        or not raw.startswith(SIGNATURE)
        or raw[12:16] != b"IHDR"
        or int.from_bytes(raw[8:12], "big") != 13
    ):
        raise ValueError("Invalid PNG container.")
    source = memoryview(raw)
    offset = len(SIGNATURE)
    while offset + 12 <= len(source):
        length = int.from_bytes(source[offset:offset+4], "big")
        kind = raw[offset+4:offset+8]
        end = offset + length + 12
        if end > len(source) or kind in {b"acTL", b"fcTL", b"fdAT"}:
            raise ValueError("Invalid PNG chunk.")
        if kind == b"IHDR" and offset != len(SIGNATURE):
            raise ValueError("Duplicate PNG header.")
        if zlib.crc32(source[offset+4:end-4]) != int.from_bytes(source[end-4:end], "big"):
            raise ValueError("Invalid PNG checksum.")
        if kind == b"IEND":
            if length or end != len(source):
                raise ValueError("Invalid PNG end.")
            return
        offset = end
    raise ValueError("Missing PNG end.")


def validate_provider_preview(raw: bytes, *, require_visible: bool = False) -> None:
    """Image/Text output contract: 512x360, single 8-bit RGB or RGBA PNG."""
    validate_png_container(raw)
    if raw[24:26] not in (b"\x08\x02", b"\x08\x06"):
        raise ValueError("Invalid provider PNG color mode.")
    try:
        with Image.open(io.BytesIO(raw), formats=["PNG"]) as image:
            if (
                image.size != (512, 360)
                or image.mode not in ("RGB", "RGBA")
                or image.n_frames != 1
            ):
                raise ValueError("Invalid provider preview.")
            image.verify()
        with Image.open(io.BytesIO(raw), formats=["PNG"]) as image:
            image.load()
            if (
                require_visible
                and image.mode == "RGBA"
                and image.getchannel("A").getextrema()[1] == 0
            ):
                raise ValueError("Invisible provider preview.")
    except (OSError, SyntaxError, Image.DecompressionBombError):
        raise ValueError("Invalid provider preview.") from None
