"""Bounded multipart wire preflight for explicitly enabled model upload endpoints."""

import re
from tempfile import TemporaryFile

from anyio import CapacityLimiter, WouldBlock
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import MultipartParser, parse_options_header
from starlette.concurrency import run_in_threadpool

from workshop_api.robot_library_upload import MAX_UPLOAD

ROBOT_UPLOAD_PATH = "/api/robot-library-admin/v1/upload"
TEAM_IMPORT_PATH = "/api/assets/v1/import"
MAX_MULTIPART_BYTES = MAX_UPLOAD + 64 * 1024
_CHUNK = 64 * 1024
_MAX_HEADER_BYTES = 4096
_MAX_FIELD_BYTES = 2048
_TYPE = re.compile(
    r'multipart/form-data;[ \t]*boundary=(?:"([A-Za-z0-9._+\-]{1,70})"|([A-Za-z0-9._+\-]{1,70}))',
    re.IGNORECASE | re.ASCII,
)
_FIELDS = {
    ROBOT_UPLOAD_PATH: frozenset({b"request_id", b"vendor_id", b"category_id", b"model_name",
                     b"model_number", b"reference_url"}),
    TEAM_IMPORT_PATH: frozenset({b"request_id", b"model_name", b"kind"}),
}


class _BadForm(ValueError):
    pass


class _TooLarge(ValueError):
    pass


class _Probe:
    def __init__(self, boundary, fields):
        self.fields = fields
        self.seen = set()
        self.ended = False
        self.parser = MultipartParser(boundary, {
            "on_part_begin": self.start_part, "on_header_field": self.header_name,
            "on_header_value": self.header_value, "on_header_end": self.finish_header,
            "on_headers_finished": self.finish_headers, "on_part_data": self.part_data,
            "on_end": self.finish,
        })

    def start_part(self):
        self.headers = {}
        self.name = bytearray()
        self.value = bytearray()
        self.header_bytes = 0
        self.file = False
        self.part_bytes = 0

    def _add_header(self, target, chunk, start, end):
        self.header_bytes += end - start
        if self.header_bytes > _MAX_HEADER_BYTES:
            raise _TooLarge()
        target.extend(chunk[start:end])

    def header_name(self, chunk, start, end):
        self._add_header(self.name, chunk, start, end)

    def header_value(self, chunk, start, end):
        self._add_header(self.value, chunk, start, end)

    def finish_header(self):
        name = bytes(self.name).lower()
        if name not in {b"content-disposition", b"content-type"} or name in self.headers:
            raise _BadForm()
        self.headers[name] = bytes(self.value)
        self.name.clear()
        self.value.clear()

    def finish_headers(self):
        disposition, attrs = parse_options_header(self.headers.get(b"content-disposition", b""))
        name = attrs.get(b"name")
        self.file = b"filename" in attrs
        if (disposition != b"form-data" or name in self.seen
                or (name != b"model" if self.file else name not in self.fields)):
            raise _BadForm()
        self.seen.add(name)

    def part_data(self, _chunk, start, end):
        self.part_bytes += end - start
        if self.part_bytes > (MAX_UPLOAD if self.file else _MAX_FIELD_BYTES):
            raise _TooLarge()

    def finish(self):
        self.ended = True


class MultipartUploadBoundary:
    """Pre-verify full request framing, spool to disk, replay bounded chunks."""

    def __init__(self):
        self.concurrent = CapacityLimiter(2)

    @staticmethod
    def boundary(content_types):
        if len(content_types) != 1 or len(content_types[0]) > 110:
            return None
        match = _TYPE.fullmatch(content_types[0])
        return (match[1] or match[2]).encode("ascii") if match else None

    async def handle(self, path, boundary, declared, receive, reject, forward):
        try:
            self.concurrent.acquire_nowait()
        except WouldBlock:
            await reject(429, "Too many uploads are running. Try again shortly.")
            return
        try:
            await self._spool(boundary, _FIELDS[path], declared, receive, reject, forward)
        finally:
            self.concurrent.release()

    @staticmethod
    async def _spool(boundary, fields, declared, receive, reject, forward):
        size = 0
        probe = _Probe(boundary, fields)
        try:
            spool = await run_in_threadpool(TemporaryFile, mode="w+b")
        except OSError:
            await reject(503, "Temporary upload storage is unavailable.")
            return
        try:
            try:
                while True:
                    event = await receive()
                    if event["type"] == "http.disconnect":
                        return
                    part = event.get("body", b"")
                    size += len(part)
                    if size > MAX_MULTIPART_BYTES:
                        raise _TooLarge()
                    for offset in range(0, len(part), _CHUNK):
                        chunk = part[offset:offset + _CHUNK]
                        probe.parser.write(chunk)
                        await run_in_threadpool(spool.write, chunk)
                    if not event.get("more_body", False):
                        break
                probe.parser.finalize()
                if declared is not None and declared != size:
                    await reject(400, "Invalid content length.")
                    return
                if not probe.ended:
                    raise _BadForm()
                await run_in_threadpool(spool.seek, 0)
            except _TooLarge:
                await reject(413, "Request body or multipart field is too large.")
                return
            except (_BadForm, MultipartParseError, UnicodeError):
                await reject(400, "Invalid multipart upload format.")
                return
            except OSError:
                await reject(503, "Temporary upload storage is unavailable.")
                return

            remaining = size

            async def replay():
                nonlocal remaining
                if remaining == 0:
                    return await receive()
                chunk = await run_in_threadpool(spool.read, _CHUNK)
                remaining -= len(chunk)
                return {"type": "http.request", "body": chunk, "more_body": remaining > 0}

            await forward(replay)
        finally:
            await run_in_threadpool(spool.close)
