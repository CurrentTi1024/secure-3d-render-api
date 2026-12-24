"""Bounded media decoding and streaming multipart for V2.3 generation."""

import base64
import hashlib
import io
import json
import re
import shutil
import subprocess
import tempfile
import unicodedata
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import UUID

from fastapi import HTTPException
from PIL import Image, ImageOps
from python_multipart import MultipartParser
from python_multipart.multipart import parse_options_header

MAX_IMAGE = 20 * 1024**2
MAX_VIDEO = 200_000_000
MAX_MULTIPART = 250_000_000
MAX_SELECTION = 48 * 1024**2
MAX_PIXELS = 16_777_216
MAX_DECODE_PIXELS = 12_000_000_000
MAX_FRAMES = 18_000
MAX_DURATION_US = 180_000_000
MAX_MASK = 2 * 1024**2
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
    if not isinstance(name, str):
        raise bad("Invalid model name.")
    name = unicodedata.normalize("NFC", name).strip()
    if (
        not name
        or len(name) > 128
        or name.upper().startswith(("SINGLE-", "ASSEMBLY-"))
        or any(
            c in "/\\" or ord(c) < 32 or ord(c) == 127 or unicodedata.category(c) == "Cs"
            for c in name
        )
    ):
        raise bad("Invalid model name.")
    return name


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
            if sum(bins[1:255]) or (nonempty and not bins[255]):
                raise ValueError()
    except (ValueError, OSError, Image.DecompressionBombError):
        raise bad("Invalid binary mask.") from None


@dataclass(frozen=True)
class UploadMeta:
    request_id: UUID
    name: str
    source_type: str
    media_sha: str
    selection: dict
    selection_raw: bytes
    selection_sha: str
    fingerprint: str


def validate_metadata(fields):
    if set(fields) != {"requestId", "name", "sourceType", "mediaSha256", "selection"}:
        raise bad("Missing or unsupported multipart fields.")
    try:
        request_id = strict_uuid(fields["requestId"].decode("utf-8"))
        name = name_suffix(fields["name"].decode("utf-8"))
        source_type = fields["sourceType"].decode("ascii")
        media_sha = fields["mediaSha256"].decode("ascii")
    except UnicodeError:
        raise bad("Invalid upload metadata.") from None
    if source_type not in ("image", "video") or not SHA.fullmatch(media_sha):
        raise bad("Invalid media type or SHA-256.")
    sel = strict_json(fields["selection"])
    required = (
        {"width", "height", "maskBase64"}
        if source_type == "image"
        else {"objectId", "revision", "width", "height", "frameCount", "masks"}
    )
    if (
        not _keys(sel, required)
        or not _number(sel["width"], 1, 8192)
        or not _number(sel["height"], 1, 8192)
        or sel["width"] * sel["height"] > MAX_PIXELS
    ):
        raise bad("Invalid selection dimensions.")
    if source_type == "video":
        masks = sel["masks"]
        if (
            not isinstance(sel["objectId"], str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", sel["objectId"])
            or not _number(sel["revision"], 1, 2147483647)
            or not _number(sel["frameCount"], 16, MAX_FRAMES)
            or not isinstance(masks, list)
            or len(masks) != 16
            or sel["frameCount"] * sel["width"] * sel["height"] > MAX_DECODE_PIXELS
        ):
            raise bad("Invalid video selection.")
        previous = (-1, -1)
        for frame in masks:
            if (
                not _keys(frame, {"frameIndex", "ptsUs", "maskBase64"})
                or not _number(frame["frameIndex"], 0, sel["frameCount"] - 1)
                or not _number(frame["ptsUs"], 0, MAX_DURATION_US)
                or frame["frameIndex"] <= previous[0]
                or frame["ptsUs"] <= previous[1]
                or not isinstance(frame["maskBase64"], str)
            ):
                raise bad("Invalid video mask frame.")
            previous = (frame["frameIndex"], frame["ptsUs"])
    else:
        if not isinstance(sel["maskBase64"], str):
            raise bad("Invalid image mask.")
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


def validate_image(file, sel):
    try:
        file.seek(0)
        with Image.open(file) as img:
            if (
                img.format not in ("PNG", "JPEG")
                or getattr(img, "n_frames", 1) != 1
                or img.width * img.height > MAX_PIXELS
                or max(img.size) > 8192
            ):
                raise ValueError()
            fmt = img.format
            img.verify()
        file.seek(0)
        with Image.open(file) as img:
            oriented = ImageOps.exif_transpose(img)
            oriented.load()
            if oriented.size != (sel["width"], sel["height"]):
                raise ValueError()
        mask_png(sel["maskBase64"], sel["width"], sel["height"])
        return ("png", "image/png") if fmt == "PNG" else ("jpg", "image/jpeg")
    except (ValueError, OSError, Image.DecompressionBombError):
        raise bad("Image or mask dimensions do not match.") from None
    finally:
        file.seek(0)


class FFprobeDecoder:
    """Bounded local FFprobe timeline validation; no playlist/demuxer auto-discovery."""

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

    def __call__(self, file, sel):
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
            duration = int(Decimal(doc["format"]["duration"]) * 1_000_000)
            if not 0 < duration <= MAX_DURATION_US:
                raise ValueError()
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
            return ext, mime
        except (OSError, KeyError, TypeError, ValueError, InvalidOperation):
            raise bad("Video timestamp, track or mask does not match.") from None
        finally:
            if path:
                Path(path).unlink(missing_ok=True)
            file.seek(0)


class MultipartInput:
    """Metadata first; caller reserves PG immediately when metadata/file boundary is parsed."""

    def __init__(self, content_type, *, spool_dir=None):
        kind, params = parse_options_header(content_type)
        boundary = params.get(b"boundary")
        if kind != b"multipart/form-data" or not boundary or not 1 <= len(boundary) <= 70:
            raise HTTPException(415, "Invalid multipart boundary.")
        self.file = tempfile.SpooledTemporaryFile(
            max_size=1024 * 1024, mode="w+b", dir=spool_dir
        )
        self.fields = {}
        self.meta = None
        self.has_file = False
        self.file_done = False
        self.ended = False
        self.total = 0
        self.size = 0
        self.hasher = hashlib.sha256()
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

    def part_begin(self):
        if self.has_file:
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
            self.meta = validate_metadata(self.fields)
            self.has_file = True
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
            if self.size > (MAX_IMAGE if self.meta.source_type == "image" else MAX_VIDEO):
                raise HTTPException(413, "Media exceeds upload limit.")
            self.hasher.update(chunk)
            self.file.write(chunk)
        else:
            limit = MAX_SELECTION if self.field_name == "selection" else 1024
            if len(self.field) + len(chunk) > limit:
                raise HTTPException(413, "Multipart metadata exceeds limit.")
            self.field.extend(chunk)

    def part_end(self):
        if self.field_name == "file":
            self.file_done = True
        else:
            self.fields[self.field_name] = bytes(self.field)

    def end(self):
        self.ended = True

    def feed(self, data):
        self.total += len(data)
        if self.total > MAX_MULTIPART:
            raise HTTPException(413, "Request body exceeds limit.")
        self.parser.write(data)

    def finish(self):
        self.parser.finalize()
        if not self.ended or not self.file_done or not self.size or not self.meta:
            raise bad("Incomplete multipart upload.")
        if self.hasher.hexdigest() != self.meta.media_sha:
            raise bad("Media SHA-256 does not match.")
        self.file.seek(0)

    def close(self):
        self.file.close()
