"""Bounded media decoding and streaming multipart for V2.4 generation."""

import base64
import hashlib
import io
import json
import re
import shutil
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import UUID

from fastapi import HTTPException
from PIL import Image, ImageOps
from python_multipart import MultipartParser
from python_multipart.multipart import parse_options_header

from .model_names import normalize_name

MAX_IMAGE = 20_000_000
MAX_VIDEO = 200_000_000
MAX_MULTIPART = 250_000_000
MAX_SELECTION = 48 * 1024**2
MAX_PIXELS = 16_777_216
MAX_DECODE_PIXELS = 12_000_000_000
MAX_FRAMES = 18_000
MAX_DURATION_US = 180_000_000
MAX_MASK = 2 * 1024**2
VIDEO_FRAME_COUNT = 16
MAX_VIDEO_FRAME_BYTES = 2 * 1024**2
MAX_VIDEO_FRAME_BUNDLE = VIDEO_FRAME_COUNT * MAX_VIDEO_FRAME_BYTES
MAX_MULTI_IMAGES = 16
MAX_MULTI_BYTES = 100 * 1024**2
# Retain the independent total decoding safety budget when image count grows.
MAX_MULTI_PIXELS = 128 * 1024**2
# Base64 expands a 2 MiB PNG to at most 2,796,204 characters. Bound raw
# metadata as well as the normalized object; whitespace cannot bypass limits.
MAX_MULTI_VIEW_METADATA = 2_796_204 + 512
SHA = re.compile(r"^[a-f0-9]{64}$")
UUID4 = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")


def bad(message="Invalid generation input."):
    return HTTPException(422, message)


def canonical(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def strict_uuid(value):
    if not isinstance(value, str) or not UUID4.fullmatch(value):
        raise bad("Invalid request ID.")
    return UUID(value)


def name_suffix(name):
    try:
        return normalize_name(name, suffix=True)
    except ValueError:
        raise bad("Invalid model name.") from None


def _unique(pairs):
    d = {}
    for k, v in pairs:
        if k in d:
            raise ValueError("Duplicate key")
        d[k] = v
    return d


def validate_unicode_scalars(value):
    # JSON permits escaped surrogate sequences syntactically; Python keeps
    # unpaired escapes as invalid Unicode code points. Validate every key/value
    # before schema processing or UTF-8 hashing; escaped valid pairs are decoded.
    stack = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, str):
            current.encode("utf-8", errors="strict")
        elif isinstance(current, dict):
            stack.extend(current.keys())
            stack.extend(current.values())
        elif isinstance(current, list):
            stack.extend(current)


def strict_json(raw):
    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique,
            parse_constant=lambda _: (_ for _ in ()).throw(ValueError()),
        )
        validate_unicode_scalars(value)
        return value
    except (ValueError, UnicodeError, RecursionError):
        raise bad("Invalid JSON metadata.") from None


def _number(v, low, high):
    return type(v) is int and low <= v <= high


def _keys(v, keys):
    return isinstance(v, dict) and set(v) == set(keys)


def mask_png(encoded, width, height, *, nonempty=True):
    if not isinstance(encoded, str) or not 12 <= len(encoded) <= 2_796_204:
        raise bad("Invalid mask encoding.")
    try:
        raw = base64.b64decode(encoded, validate=True)
        if len(raw) > MAX_MASK or base64.b64encode(raw).decode() != encoded:
            raise ValueError()
        with Image.open(io.BytesIO(raw)) as img:
            if (
                img.format != "PNG"
                or img.mode != "L"
                or img.size != (width, height)
                or getattr(img, "n_frames", 1) != 1
            ):
                raise ValueError()
            img.verify()
        with Image.open(io.BytesIO(raw)) as img:
            img.load()
            bins = img.histogram()
            # A SAM binary mask may be encoded 0/1 rather than 0/255.
            # Only the unambiguous binary representation is losslessly
            # normalized. Never threshold probability/grayscale masks.
            if not sum(bins[1:255]) and (not nonempty or bins[255]):
                return encoded
            if bins[1] and not sum(bins[2:]):
                normalized = io.BytesIO()
                img.point([0] + [255] * 255).save(normalized, format="PNG")
                if normalized.tell() > MAX_MASK:
                    raise ValueError()
                return base64.b64encode(normalized.getvalue()).decode("ascii")
            raise ValueError()
    except (ValueError, OSError, Image.DecompressionBombError):
        raise bad("Invalid binary mask.") from None


@dataclass(frozen=True)
class UploadMeta:
    request_id: UUID
    name: str
    source_type: str
    media_sha: str | None
    selection: dict
    selection_raw: bytes
    selection_sha: str
    fingerprint: str

    @property
    def multi_image(self):
        return self.source_type == "image" and "views" in self.selection

    @property
    def video_frames(self):
        return self.source_type == "video" and "views" in self.selection

    @property
    def image_bundle(self):
        return self.multi_image or self.video_frames


@dataclass(frozen=True)
class MultiImageLimits:
    max_images: int = MAX_MULTI_IMAGES
    max_bytes: int = MAX_MULTI_BYTES
    max_pixels: int = 4 * MAX_PIXELS

    def __post_init__(self):
        if not (
            _number(self.max_images, 2, MAX_MULTI_IMAGES)
            and _number(self.max_bytes, 1, MAX_MULTI_BYTES)
            and _number(self.max_pixels, MAX_PIXELS, MAX_MULTI_PIXELS)
        ):
            raise ValueError("Invalid multi-image limits.")


def validate_metadata(fields, multi_image_limits=None):
    required_fields = {"requestId", "name", "sourceType", "selection"}
    has_media_sha = "mediaSha256" in fields
    if set(fields) != required_fields | ({"mediaSha256"} if has_media_sha else set()):
        raise bad("Missing or unsupported multipart fields.")
    try:
        request_id = strict_uuid(fields["requestId"].decode("utf-8"))
        name = name_suffix(fields["name"].decode("utf-8"))
        source_type = fields["sourceType"].decode("ascii")
        media_sha = fields["mediaSha256"].decode("ascii") if has_media_sha else None
    except UnicodeError:
        raise bad("Invalid upload metadata.") from None
    if source_type not in ("image", "video") or (has_media_sha and not SHA.fullmatch(media_sha)):
        raise bad("Invalid media type or SHA-256.")
    sel = strict_json(fields["selection"])
    if not has_media_sha:
        is_video = source_type == "video"
        required = {"propagationId", "width", "height", "frameCount", "views"} if is_video else {"views"}
        if not _keys(sel, required):
            raise bad("Missing or unsupported multipart fields.")
        if is_video:
            if (
                not isinstance(sel["propagationId"], str)
                or not UUID4.fullmatch(sel["propagationId"])
                or not _number(sel["width"], 1, 8192)
                or not _number(sel["height"], 1, 8192)
                or sel["width"] * sel["height"] > MAX_PIXELS
                or not _number(sel["frameCount"], VIDEO_FRAME_COUNT, MAX_FRAMES)
                or sel["frameCount"] * sel["width"] * sel["height"] > MAX_DECODE_PIXELS
            ):
                raise bad("Invalid video selection.")
            lower = upper = VIDEO_FRAME_COUNT
        else:
            if multi_image_limits is None:
                raise bad("Multi-image generation is not enabled.")
            lower, upper = 2, multi_image_limits.max_images
        if len(fields["selection"]) > upper * MAX_MULTI_VIEW_METADATA + 1024:
            raise HTTPException(413, "Image bundle selection exceeds upload limit.")
        views = sel["views"]
        if not isinstance(views, list) or not lower <= len(views) <= upper:
            raise bad("Invalid image bundle view count.")
        hashes = set()
        pixels = 0
        previous = (-1, -1)
        for view in views:
            required = {"mediaSha256", "maskBase64"} | ({"frameIndex", "ptsUs"} if is_video else {"width", "height"})
            if (
                not _keys(view, required)
                or not isinstance(view["mediaSha256"], str)
                or not SHA.fullmatch(view["mediaSha256"])
                or not isinstance(view["maskBase64"], str)
                or not 12 <= len(view["maskBase64"]) <= 2_796_204
            ):
                raise bad("Invalid image bundle selection.")
            if is_video:
                if (
                    not _number(view["frameIndex"], 0, sel["frameCount"] - 1)
                    or not _number(view["ptsUs"], 0, MAX_DURATION_US)
                    or view["frameIndex"] <= previous[0]
                    or view["ptsUs"] <= previous[1]
                ):
                    raise bad("Invalid video frame order or timestamp.")
                previous = (view["frameIndex"], view["ptsUs"])
                # Same image bytes may occur at distinct times in a still video.
            else:
                if (
                    view["mediaSha256"] in hashes
                    or not _number(view["width"], 1, 8192)
                    or not _number(view["height"], 1, 8192)
                    or view["width"] * view["height"] > MAX_PIXELS
                ):
                    raise bad("Invalid multi-image selection.")
                hashes.add(view["mediaSha256"])
                pixels += view["width"] * view["height"]
                if pixels > multi_image_limits.max_pixels:
                    raise bad("Multi-image decoded pixel budget exceeded.")
        normalized = canonical(sel)
        if len(normalized) > MAX_SELECTION:
            raise bad("Selection is too large.")
        selection_sha = hashlib.sha256(normalized).hexdigest()
        fp = digest({"name": name, "sourceType": source_type, "selectionSha256": selection_sha})
        return UploadMeta(request_id, name, source_type, None, sel, normalized, selection_sha, fp)
    # Formal generation never accepts the original movie. It needs exactly the
    # provider-selected still frames and masks; video upload remains on the A service.
    if (
        source_type != "image"
        or not _keys(sel, {"width", "height", "maskBase64"})
        or not _number(sel["width"], 1, 8192)
        or not _number(sel["height"], 1, 8192)
        or sel["width"] * sel["height"] > MAX_PIXELS
        or not isinstance(sel["maskBase64"], str)
    ):
        raise bad("Invalid image selection or legacy video upload.")
    normalized = canonical(sel)
    if len(normalized) > MAX_SELECTION:
        raise bad("Selection is too large.")
    selection_sha = hashlib.sha256(normalized).hexdigest()
    fp = digest(
        {
            "name": name,
            "sourceType": source_type,
            "mediaSha256": media_sha,
            "selectionSha256": selection_sha,
        }
    )
    return UploadMeta(
        request_id, name, source_type, media_sha, sel, normalized, selection_sha, fp
    )


def validate_image(file, sel, *, rgb_frame=False, return_mask=False):
    try:
        file.seek(0)
        with Image.open(file) as img:
            if (
                img.format not in ("PNG", "JPEG")
                or getattr(img, "n_frames", 1) != 1
                or img.width * img.height > MAX_PIXELS
                or max(img.size) > 8192
                or (rgb_frame and img.mode != "RGB")
            ):
                raise ValueError()
            fmt = img.format
            img.verify()
        file.seek(0)
        with Image.open(file) as img:
            if rgb_frame and img.getexif().get(274, 1) != 1:
                raise ValueError()
            oriented = ImageOps.exif_transpose(img)
            oriented.load()
            if oriented.size != (sel["width"], sel["height"]):
                raise ValueError()
        normalized = mask_png(sel["maskBase64"], sel["width"], sel["height"])
        result = ("png", "image/png") if fmt == "PNG" else ("jpg", "image/jpeg")
        return (*result, normalized) if return_mask else result
    except (ValueError, OSError, Image.DecompressionBombError):
        raise bad("Image or mask dimensions do not match.") from None
    finally:
        file.seek(0)


def pack_multi_image(meta, files, limits, spool_dir=None):
    """Build the immutable private media archive. Only server-chosen paths.

    The selection committed to storage includes matching generated names and
    the independently verified per-file SHA; the upload fingerprint remains
    tied to the original ordered client metadata for retry/fencing.
    """
    if meta.video_frames:
        count_bounds = len(files) == VIDEO_FRAME_COUNT
        max_file, max_total = MAX_VIDEO_FRAME_BYTES, MAX_VIDEO_FRAME_BUNDLE
    else:
        count_bounds = meta.multi_image and limits is not None and 2 <= len(files) <= limits.max_images
        max_file, max_total = MAX_IMAGE, limits.max_bytes if limits else 0
    if not count_bounds:
        raise bad("Invalid image bundle upload.")
    views = meta.selection["views"]
    if len(files) != len(views):
        raise bad("Multi-image file count does not match selection.")
    packed = tempfile.TemporaryFile(mode="w+b", dir=spool_dir)
    try:
        total = 0
        final_views = []
        with zipfile.ZipFile(packed, "w", compression=zipfile.ZIP_STORED, allowZip64=False) as archive:
            for i, (file, view) in enumerate(zip(files, views, strict=True)):
                geometry = ({**view, "width": meta.selection["width"], "height": meta.selection["height"]}
                            if meta.video_frames else view)
                ext, _, normalized = validate_image(file, geometry, rgb_frame=meta.video_frames, return_mask=True)
                name = f"{i:03d}.{ext}"
                entry = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                entry.create_system = 3
                entry.external_attr = 0o100644 << 16
                sha = hashlib.sha256()
                size = 0
                with archive.open(entry, "w") as member:
                    for chunk in iter(lambda: file.read(1024 * 1024), b""):
                        size += len(chunk)
                        total += len(chunk)
                        if size > max_file or total > max_total:
                            raise HTTPException(413, "Multi-image media exceeds upload limit.")
                        sha.update(chunk)
                        member.write(chunk)
                if not size or sha.hexdigest() != view["mediaSha256"]:
                    raise bad("Multi-image file SHA-256 does not match selection.")
                final_views.append({**view, "maskBase64": normalized, "fileName": name})
                file.seek(0)
        size = packed.tell()
        # Local ZIP overhead only; source media are already bounded independently.
        if not 0 < size <= max_total + 1024 * len(files):
            raise HTTPException(413, "Multi-image archive exceeds upload limit.")
        packed.seek(0)
        sha = hashlib.sha256()
        for chunk in iter(lambda: packed.read(1024 * 1024), b""):
            sha.update(chunk)
        packed.seek(0)
        sel = {**meta.selection, "views": final_views}
        selection_raw = canonical(sel)
        if len(selection_raw) > MAX_SELECTION:
            raise bad("Selection is too large.")
        updated = replace(
            meta, media_sha=sha.hexdigest(), selection=sel, selection_raw=selection_raw,
            selection_sha=hashlib.sha256(selection_raw).hexdigest(),
        )
        return packed, size, updated
    except BaseException:
        packed.close()
        raise


class FFprobeDecoder:
    """Bounded FFprobe helper for the isolated provider fixture and historical smoke tests.

    Formal Workbench generation accepts only selected still images and masks; the
    application bootstrap does not construct this decoder or inspect raw video.
    """

    def __init__(self, command, *, seconds=120, spool_dir=None):
        self.command = str(command) if command else None
        self.seconds = seconds
        self.spool_dir = spool_dir

    @staticmethod
    def _magic(file):
        file.seek(0)
        first = file.read(4096)
        file.seek(0)
        # Force a known container parser, rejecting playlist/concat/external URL inputs first.
        if len(first) >= 16 and first[4:8] == b"ftyp":
            size = int.from_bytes(first[:4], "big")
            brands = {first[i : i + 4] for i in range(8, min(size, len(first)), 4)}
            if size >= 16 and brands & {
                b"isom",
                b"iso2",
                b"mp41",
                b"mp42",
                b"avc1",
                b"dash",
                b"MSNV",
                b"M4V ",
                b"iso5",
                b"iso6",
            }:
                return "mov", "mp4", "video/mp4"
        if first.startswith(b"\x1a\x45\xdf\xa3") and b"\x42\x82\x84webm" in first:
            return "matroska", "webm", "video/webm"
        raise bad("Unsupported video container.")

    def _command(self, fmt, path, extra):
        args = [
            self.command,
            "-v",
            "error",
            "-threads",
            "1",
            "-protocol_whitelist",
            "file,pipe",
            "-f",
            fmt,
        ]
        # The mov demuxer must not resolve external track references.
        if fmt == "mov":
            args += ["-enable_drefs", "0"]
        return [*args, *extra, path]

    def _probe(self, fmt, path, extra, deadline, consume):
        """Separate stdout file handles avoid unbounded pipe buffering and shared offsets."""
        import time

        outpath = None
        proc = None
        try:
            with tempfile.NamedTemporaryFile(
                suffix=".ffprobe", dir=self.spool_dir, delete=False
            ) as f:
                outpath = f.name
            with open(outpath, "wb") as writer:
                proc = subprocess.Popen(
                    self._command(fmt, path, extra),
                    stdout=writer,
                    stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                with open(outpath, "rb") as reader:
                    while True:
                        if time.monotonic() > deadline:
                            raise bad("Video decoding time limit exceeded.")
                        if Path(outpath).stat().st_size > 12 * 1024**2:
                            raise bad("Video metadata exceeds limit.")
                        consume(reader, False)
                        if proc.poll() is not None:
                            consume(reader, True)
                            break
                        time.sleep(0.02)
                if proc.returncode:
                    raise bad("Unsupported or corrupt video.")
        finally:
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait()
            if outpath:
                Path(outpath).unlink(missing_ok=True)

    def __call__(self, file, sel, *, max_duration_us=MAX_DURATION_US, return_duration=False):
        import time

        if not self.command:
            raise HTTPException(503, "Video decoding is temporarily unavailable.")
        path = None
        try:
            fmt, ext, mime = self._magic(file)
            deadline = time.monotonic() + self.seconds
            with tempfile.NamedTemporaryFile(
                suffix=f".{ext}", dir=self.spool_dir, delete=False
            ) as tmp:
                path = tmp.name
                file.seek(0)
                shutil.copyfileobj(file, tmp, length=1024 * 1024)
            metadata = bytearray()

            def preflight(reader, done):
                metadata.extend(reader.read(12 * 1024**2 + 1 - len(metadata)))
                if len(metadata) > 1024 * 1024:
                    raise bad("Video track metadata exceeds limit.")

            self._probe(
                fmt,
                path,
                ["-show_streams", "-show_format", "-of", "json"],
                min(deadline, time.monotonic() + 15),
                preflight,
            )
            doc = json.loads(metadata)
            tracks = [x for x in doc.get("streams", []) if x.get("codec_type") == "video"]
            if len(tracks) != 1:
                raise ValueError()
            track = tracks[0]
            if (track["width"], track["height"]) != (sel["width"], sel["height"]):
                raise ValueError()
            if any(
                side.get("side_data_type") == "Display Matrix"
                and ("rotation" not in side or float(side["rotation"]) != 0)
                for side in track.get("side_data_list", [])
            ) or float(track.get("tags", {}).get("rotate", 0)):
                raise ValueError("Unsupported orientation.")
            if track["width"] * track["height"] > MAX_PIXELS:
                raise ValueError()
            exact_duration = Decimal(doc["format"]["duration"]) * 1_000_000
            if not 0 < exact_duration <= min(MAX_DURATION_US, max_duration_us):
                raise bad("Video exceeds the current duration limit.")
            duration = int(exact_duration)
            selected = {m["frameIndex"]: m["ptsUs"] for m in sel["masks"]}
            partial = bytearray()
            count = 0
            first = None
            previous = -1
            pixels = 0

            def frames(reader, done):
                nonlocal count, first, previous, pixels
                while True:
                    raw = reader.read(65536)
                    if not raw:
                        break
                    partial.extend(raw)
                    while b"\n" in partial:
                        line, _, rest = partial.partition(b"\n")
                        partial[:] = rest
                        if not line.strip():
                            continue
                        if len(line) > 4096:
                            raise ValueError()
                        frame = dict(
                            item.split("=", 1)
                            for item in line.decode("ascii").strip().split("|")
                            if "=" in item
                        )
                        if frame.get("media_type") != "video":
                            raise ValueError()
                        w, h = int(frame["width"]), int(frame["height"])
                        if (w, h) != (sel["width"], sel["height"]):
                            raise ValueError()
                        count += 1
                        pixels += w * h
                        if (
                            count > MAX_FRAMES
                            or count > sel["frameCount"]
                            or pixels > MAX_DECODE_PIXELS
                        ):
                            raise ValueError()
                        pts = int(Decimal(frame["best_effort_timestamp_time"]) * 1_000_000)
                        if first is None:
                            first = pts
                        pts -= first
                        if pts <= previous or pts >= duration:
                            raise ValueError()
                        previous = pts
                        if count - 1 in selected and selected[count - 1] != pts:
                            raise ValueError()
                    if len(partial) > 4096:
                        raise ValueError()
                if done and partial.strip():
                    raise ValueError()

            self._probe(
                fmt,
                path,
                [
                    "-select_streams",
                    "v:0",
                    "-show_frames",
                    "-show_entries",
                    "frame=media_type,width,height,best_effort_timestamp_time",
                    "-of",
                    "compact=p=0:nk=0",
                ],
                deadline,
                frames,
            )
            if count != sel["frameCount"]:
                raise ValueError()
            for m in sel["masks"]:
                mask_png(m["maskBase64"], sel["width"], sel["height"])
            return (ext, mime, duration) if return_duration else (ext, mime)
        except (OSError, KeyError, TypeError, ValueError, InvalidOperation):
            raise bad("Video timestamp, track or mask does not match.") from None
        finally:
            if path:
                Path(path).unlink(missing_ok=True)
            file.seek(0)


class MultipartInput:
    """Metadata first; caller reserves PG immediately when metadata/file boundary is parsed."""

    def __init__(self, content_type, *, spool_dir=None, multi_image_limits=None,
                 image_max_bytes=None):
        kind, params = parse_options_header(content_type)
        boundary = params.get(b"boundary")
        if kind != b"multipart/form-data" or not boundary or not 1 <= len(boundary) <= 70:
            raise HTTPException(415, "Invalid multipart boundary.")
        self.file = tempfile.SpooledTemporaryFile(
            max_size=1024 * 1024, mode="w+b", dir=spool_dir
        )
        self.files = []
        self.current_file = self.file
        self.spool_dir = spool_dir
        self.multi_image_limits = multi_image_limits
        self.image_max_bytes = min(image_max_bytes if image_max_bytes is not None else MAX_IMAGE, MAX_IMAGE)
        self.fields = {}
        self.meta = None
        self.has_file = False
        self.file_done = False
        self.ended = False
        self.total = 0
        self.size = 0
        self.part_size = 0
        self.hasher = hashlib.sha256()
        self.terminal = b"\r\n--" + boundary + b"--"
        self.terminal_seen = False
        self.tail = b""
        self.parser = MultipartParser(
            boundary,
            {
                f"on_{name}": getattr(self, name)
                for name in (
                    "part_begin",
                    "header_field",
                    "header_value",
                    "header_end",
                    "headers_finished",
                    "part_data",
                    "part_end",
                    "end",
                )
            },
            max_size=MAX_MULTIPART,
        )

    @property
    def bundle_max_bytes(self):
        return MAX_VIDEO_FRAME_BUNDLE if self.meta.video_frames else self.multi_image_limits.max_bytes

    @property
    def bundle_max_count(self):
        return VIDEO_FRAME_COUNT if self.meta.video_frames else self.multi_image_limits.max_images

    def part_begin(self):
        if self.has_file and (not self.meta.image_bundle or len(self.files) >= len(self.meta.selection["views"])):
            raise bad("File must be the final multipart field.")
        self.headers = {}
        self.header_name = bytearray()
        self.header_data = bytearray()
        self.field_name = None
        self.field = bytearray()

    def header_field(self, data, start, end):
        self.header_name.extend(data[start:end])
        if len(self.header_name) > 128:
            raise bad("Multipart header too long.")

    def header_value(self, data, start, end):
        self.header_data.extend(data[start:end])
        if len(self.header_data) > 4096:
            raise bad("Multipart header too long.")

    def header_end(self):
        name = bytes(self.header_name).lower()
        if name in self.headers or len(self.headers) >= 8:
            raise bad("Invalid multipart headers.")
        self.headers[name] = bytes(self.header_data)
        self.header_name.clear()
        self.header_data.clear()

    def headers_finished(self):
        kind, params = parse_options_header(self.headers.get(b"content-disposition", b""))
        if kind != b"form-data":
            raise bad("Invalid multipart disposition.")
        try:
            self.field_name = params[b"name"].decode("ascii")
        except (KeyError, UnicodeError):
            raise bad("Invalid multipart field name.") from None
        if self.field_name == "file":
            if b"filename" not in params:
                raise bad("File is required.")
            if self.meta is None:
                self.meta = validate_metadata(self.fields, self.multi_image_limits)
            elif not self.meta.image_bundle or len(self.files) >= len(self.meta.selection["views"]):
                raise bad("Multi-image file count does not match selection.")
            if self.files:
                self.current_file = tempfile.TemporaryFile(mode="w+b", dir=self.spool_dir)
            self.files.append(self.current_file)
            self.part_size = 0
            self.hasher = hashlib.sha256()
            self.has_file = True
        elif self.has_file:
            raise bad("All metadata must precede file parts.")
        elif (
            self.field_name in self.fields
            or self.field_name
            not in {"requestId", "name", "sourceType", "mediaSha256", "selection"}
            or (
                b"filename" in params
                and not (
                    self.field_name == "selection"
                    and parse_options_header(self.headers.get(b"content-type", b""))[0]
                    == b"application/json"
                )
            )
        ):
            raise bad("Duplicate or unsupported multipart field.")
        # Browser FormData appends application/json Blob as selection with a filename
        # (usually "blob"). It remains bounded metadata, never a second file or a path.
        # Old clients that send selection as a plain field remain supported.

    def part_data(self, data, start, end):
        chunk = data[start:end]
        if self.field_name == "file":
            self.size += len(chunk)
            self.part_size += len(chunk)
            if self.part_size > (MAX_VIDEO_FRAME_BYTES if self.meta.video_frames else self.image_max_bytes):
                raise HTTPException(413, "Media exceeds upload limit.")
            if self.meta.image_bundle and self.size > self.bundle_max_bytes:
                raise HTTPException(413, "Multi-image media exceeds upload limit.")
            self.hasher.update(chunk)
            self.current_file.write(chunk)
        else:
            limit = MAX_SELECTION if self.field_name == "selection" else 1024
            if len(self.field) + len(chunk) > limit:
                raise HTTPException(413, "Multipart metadata exceeds limit.")
            self.field.extend(chunk)

    def part_end(self):
        if self.field_name == "file":
            if self.meta.image_bundle:
                view = self.meta.selection["views"][len(self.files) - 1]
                if not self.part_size or self.hasher.hexdigest() != view["mediaSha256"]:
                    raise bad("Multi-image file SHA-256 does not match selection.")
                self.current_file.seek(0)
            self.file_done = True
        else:
            self.fields[self.field_name] = bytes(self.field)

    def end(self):
        self.ended = True

    def feed(self, data):
        self.total += len(data)
        if self.total > MAX_MULTIPART:
            raise HTTPException(413, "Request body exceeds limit.")
        if self.meta is not None and self.meta.image_bundle and self.total > (
            self.bundle_max_bytes
            + self.bundle_max_count * MAX_MULTI_VIEW_METADATA
            + 1024 * 1024
        ):
            raise HTTPException(413, "Multi-image request body exceeds limit.")
        # python-multipart may ignore epilogue data after a complete body.
        # Retain only a tiny delimiter window and reject hidden extra parts.
        if self.terminal_seen:
            self.tail += data
        else:
            scan = self.tail + data
            index = scan.find(self.terminal)
            if index < 0:
                self.tail = scan[-len(self.terminal) + 1:]
            else:
                self.terminal_seen = True
                self.tail = scan[index + len(self.terminal):]
        if self.terminal_seen and self.tail not in (b"", b"\r", b"\r\n"):
            raise bad("Invalid trailing multipart data.")
        self.parser.write(data)

    def finish(self):
        self.parser.finalize()
        if not self.ended or not self.terminal_seen or not self.file_done or not self.size or not self.meta:
            raise bad("Incomplete multipart upload.")
        if self.meta.image_bundle:
            if len(self.files) != len(self.meta.selection["views"]):
                raise bad("Multi-image file count does not match selection.")
        elif self.hasher.hexdigest() != self.meta.media_sha:
            raise bad("Media SHA-256 does not match.")
        self.file.seek(0)

    def close(self):
        self.file.close()
        for file in self.files[1:]:
            file.close()
