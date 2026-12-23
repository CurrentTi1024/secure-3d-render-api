"""Test-only synchronous wire injector for a tiny known synthetic GLB; never production."""

from time import monotonic

import httpx


class RetryWireFault(httpx.BaseTransport):
    def __init__(self):
        self.native = httpx.HTTPTransport(trust_env=False)
        self.mode = None
        self.fixture = None
        self.records = []

    def arm(self, mode, fixture):
        assert mode in {"once", "persistent", "busy"}
        assert 0 < len(fixture) < 64 * 1024 and fixture.startswith(b"glTF")
        self.mode, self.fixture = mode, fixture
        self.records = []

    def stop(self):
        self.mode = None
        self.fixture = None
        return list(self.records)

    def close(self):
        self.native.close()

    def handle_request(self, request):
        if self.mode is None or not request.url.path.endswith("/frame"):
            return self.native.handle_request(request)
        assert request.method == "POST"
        record = {
            "start": monotonic(),
            "timeout": dict(request.extensions["timeout"]),
            "boundary": request.headers["Content-Type"],
        }
        self.records.append(record)
        if self.mode == "busy":
            # Explicit controlled generic 503 at the transport boundary; no
            # Render capacity assertion is inferred from this synthetic response.
            record.update(status=503, marker=None, mutated=False)
            return httpx.Response(503, headers={"Retry-After": "1"}, json={
                "code": 503, "message": "Render worker busy", "data": None,
            })

        body = request.read()
        assert len(body) < 128 * 1024 and len(body) == int(request.headers["Content-Length"])
        assert body.count(self.fixture) == 1
        mutate = self.mode == "persistent" or len(self.records) == 1
        if mutate:
            # Preserve framing/byte length and manifest, corrupt only one byte
            # of known synthetic geometry in-flight. Never mutate stored bytes.
            raw = self.fixture
            corrupt = raw[:-1] + bytes([raw[-1] ^ 1])
            replacement = body.replace(raw, corrupt, 1)
            assert len(replacement) == len(body) and replacement != body
            request.stream = httpx.ByteStream(replacement)
        record["mutated"] = mutate
        response = self.native.handle_request(request)
        record.update(
            status=response.status_code,
            marker=response.headers.get("X-Render-Reject-Reason"),
            retry_after=response.headers.get("Retry-After"),
        )
        return response
