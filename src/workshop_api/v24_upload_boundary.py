"""Strict, authenticated model multipart framing before FastAPI form extraction."""

import asyncio
import re
import unicodedata
from tempfile import TemporaryFile
from uuid import UUID

from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import MultipartParser

MODEL_LIMIT = 32 * 1024**2
RECEIVE_TIMEOUT_SECONDS = 60
CHUNK = 64 * 1024
FIELDS = {
    "/api/workbench/v1/asset/import": ({"name", "kind", "requestId", "mediaSha256"}, set()),
    "/api/workbench/v1/library/upload": (
        {"name", "vendorId", "categoryId", "requestId", "mediaSha256"},
        {"referenceUrl", "assetType"},
    ),
}
_TYPE = re.compile(
    r'multipart/form-data;[ \t]*boundary=(?:"([A-Za-z0-9._+\-]{1,70})"|([A-Za-z0-9._+\-]{1,70}))',
    re.IGNORECASE | re.ASCII,
)
_PARAM = re.compile(rb';[ \t]*(name|filename)="([^"\r\n]*)"', re.ASCII)
_MEDIA = re.compile(
    rb"[a-zA-Z0-9!#$&^_.+-]+/[a-zA-Z0-9!#$&^_.+-]+(?:;[ ]*charset=utf-8)?", re.I
)


class BadForm(ValueError):
    pass


class TooLarge(ValueError):
    pass


def boundary_from_type(content_type):
    match = _TYPE.fullmatch(content_type)
    return (match[1] or match[2]).encode("ascii") if match else None


def _unicode(data):
    value = data.decode("utf-8", errors="strict")
    if any(unicodedata.category(c) in {"Cc", "Cs", "Cf"} for c in value):
        raise BadForm()
    return value


class Probe:
    def __init__(self, boundary, path):
        self.required, self.optional = FIELDS[path]
        self.seen = set()
        self.ended = False
        self.start = b"--" + boundary + b"\r\n"
        self.prefix = b""
        self.terminal = b"\r\n--" + boundary + b"--"
        self.tail = b""
        self.terminal_seen = False
        self.parser = MultipartParser(
            boundary,
            {
                "on_part_begin": self.start_part,
                "on_header_field": self.header_name,
                "on_header_value": self.header_value,
                "on_header_end": self.finish_header,
                "on_headers_finished": self.finish_headers,
                "on_part_data": self.part_data,
                "on_part_end": self.finish_part,
                "on_end": self.finish,
            },
        )

    def start_part(self):
        self.headers = {}
        self.name = bytearray()
        self.value = bytearray()
        self.header_bytes = 0
        self.file = False
        self.part_bytes = 0
        self.field = bytearray()

    def _add_header(self, target, chunk, start, end):
        self.header_bytes += end - start
        if self.header_bytes > 4096:
            raise TooLarge()
        target.extend(chunk[start:end])

    def header_name(self, chunk, start, end):
        self._add_header(self.name, chunk, start, end)

    def header_value(self, chunk, start, end):
        self._add_header(self.value, chunk, start, end)

    def finish_header(self):
        name = bytes(self.name).lower()
        if name not in {b"content-disposition", b"content-type"} or name in self.headers:
            raise BadForm()
        self.headers[name] = bytes(self.value)
        self.name.clear()
        self.value.clear()

    def finish_headers(self):
        raw = self.headers.get(b"content-disposition", b"")
        if not raw.startswith(b"form-data"):
            raise BadForm()
        attrs = {}
        pos = len(b"form-data")
        while pos < len(raw):
            match = _PARAM.match(raw, pos)
            if not match or match[1] in attrs:
                raise BadForm()
            attrs[match[1]] = _unicode(match[2])
            pos = match.end()
        name = attrs.get(b"name")
        self.file = b"filename" in attrs
        if name in self.seen or (
            name != "file" if self.file else name not in self.required | self.optional
        ):
            raise BadForm()
        if self.file and not attrs[b"filename"]:
            raise BadForm()
        media = self.headers.get(b"content-type")
        if media is not None and not _MEDIA.fullmatch(media):
            raise BadForm()
        self.seen.add(name)
        self.field_name = name

    def part_data(self, chunk, start, end):
        self.part_bytes += end - start
        if self.part_bytes > (MODEL_LIMIT if self.file else 8192):
            raise TooLarge()
        if not self.file:
            self.field.extend(chunk[start:end])

    def finish_part(self):
        if not self.file:
            value = _unicode(self.field)
            # UUIDs must be canonical; UUID version for creation is checked by
            # the domain receipt layer, which also allows historical replay.
            if self.field_name in {"requestId", "vendorId", "categoryId"}:
                try:
                    if str(UUID(value)) != value:
                        raise BadForm()
                except ValueError as exc:
                    raise BadForm() from exc

    def finish(self):
        self.ended = True

    def write(self, chunk):
        if len(self.prefix) < len(self.start):
            self.prefix += chunk[: len(self.start) - len(self.prefix)]
            if not self.start.startswith(self.prefix):
                raise BadForm()
        # python-multipart ignores epilogue bytes. Reject them explicitly, including
        # a second body in one ASGI event or spread across events.
        if self.terminal_seen:
            self.tail += chunk
        else:
            data = self.tail + chunk
            end = data.find(self.terminal)
            if end >= 0:
                self.terminal_seen = True
                self.tail = data[end + len(self.terminal) :]
            else:
                self.tail = data[-len(self.terminal) + 1 :]
        if self.terminal_seen and self.tail not in (b"", b"\r", b"\r\n"):
            raise BadForm()
        self.parser.write(chunk)

    def finalize(self):
        self.parser.finalize()
        if (
            not self.ended
            or not self.terminal_seen
            or self.tail not in (b"", b"\r\n")
            or not (self.required | {"file"}) <= self.seen
        ):
            raise BadForm()


async def _disk_call(fn, *args):
    # Cancellation must not close a temporary file still being used by the
    # worker thread. No orphaned disk operation may outlive the upload slot.
    task = asyncio.create_task(asyncio.to_thread(fn, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # Even repeated task cancellation must not let the writer escape the
        # spool lifetime. Consume a disk exception without masking cancellation.
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled():
            task.exception()
        raise


async def spool_and_forward(*, path, boundary, receive, reject, forward):
    probe = Probe(boundary, path)
    try:
        spool = TemporaryFile(mode="w+b")
    except OSError:
        return await reject(503, "Temporary upload storage is unavailable.")
    size = 0
    try:
        try:
            # One monotonic deadline across all chunks, not a renewable idle timeout.
            async with asyncio.timeout(RECEIVE_TIMEOUT_SECONDS):
                while True:
                    event = await receive()
                    if event["type"] == "http.disconnect":
                        return
                    data = event.get("body", b"")
                    size += len(data)
                    for offset in range(0, len(data), CHUNK):
                        chunk = data[offset : offset + CHUNK]
                        probe.write(chunk)
                        await _disk_call(spool.write, chunk)
                    if not event.get("more_body", False):
                        break
                probe.finalize()
                await _disk_call(spool.seek, 0)
        except TimeoutError:
            return await reject(504, "Upload receive deadline exceeded.")
        except TooLarge:
            return await reject(413, "Request body or multipart field is too large.")
        except (BadForm, MultipartParseError, UnicodeError):
            return await reject(400, "Invalid multipart upload format.")
        except OSError:
            return await reject(503, "Temporary upload storage is unavailable.")
        remaining = size

        async def replay():
            nonlocal remaining
            if remaining <= 0:
                return await receive()
            chunk = await _disk_call(spool.read, CHUNK)
            remaining -= len(chunk)
            return {"type": "http.request", "body": chunk, "more_body": remaining > 0}

        return await forward(replay)
    finally:
        spool.close()
