"""Explicit precompute integrity retry only; no generic 503 retry."""

import asyncio
import threading

import anyio
import httpx
import pytest
from fastapi import HTTPException
from test_render_request_integrity import wire_parts

from workshop_api import render_client_v1 as transport

ORIGIN = "http://render.test"
TOKEN = "synthetic-render-test-token-32chars"
FILES = {"a": b"glTF\0\xff", "b": b"PK\x03\x04\r\n"}
HEADER = {"X-Render-Reject-Reason": "asset-integrity", "Retry-After": "1"}
BODY = {"code": 503, "message": "Asset transfer integrity check failed", "data": None}


def rejection(*, headers=None, data=None, status=503):
    return httpx.Response(
        status, json=BODY if data is None else data,
        headers=HEADER if headers is None else headers,
    )


def success():
    return httpx.Response(200, json={"code": 0, "message": "OK", "data": {"image": "iVBORw0KGgo"}})


def setup_clock(monkeypatch):
    elapsed = [0.0]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        elapsed[0] += seconds

    monkeypatch.setattr(transport, "monotonic", lambda: elapsed[0])
    monkeypatch.setattr(transport, "sleep", sleep)
    return elapsed, sleeps


def test_one_retry_exact_bytes_new_multipart_and_residual_timeout(monkeypatch):
    elapsed, sleeps = setup_clock(monkeypatch)
    requests = []

    def handle(request):
        wire_parts(request, FILES)
        requests.append((request.headers["Content-Type"], request.extensions["timeout"]))
        elapsed[0] += 0.5
        return rejection() if len(requests) == 1 else success()

    with httpx.Client(transport=httpx.MockTransport(handle),
                      timeout=httpx.Timeout(5, connect=3, pool=2)) as client:
        render = transport.PostRenderClient(client, origin=ORIGIN, token=TOKEN, canonical=True)
        assert render.call("frame", FILES)["image"] == "iVBORw0KGgo"
    assert sleeps == [1.0]
    assert len(requests) == 2 and requests[0][0] != requests[1][0]
    assert requests[0][1] == {"connect": 3, "read": 5, "write": 5, "pool": 2}
    assert requests[1][1] == {"connect": 3, "read": 3.5, "write": 3.5, "pool": 2}


@pytest.mark.parametrize("second", [rejection(), rejection(headers={"Retry-After": "1"}), success()])
def test_persistent_or_busy_second_response_never_retried(monkeypatch, second):
    _, sleeps = setup_clock(monkeypatch)
    calls = []

    def handle(request):
        calls.append(request)
        return rejection() if len(calls) == 1 else second

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        render = transport.PostRenderClient(client, origin=ORIGIN, token=TOKEN, canonical=True)
        if second.status_code == 200:
            assert render.call("frame", FILES)["image"]
        else:
            with pytest.raises(HTTPException) as exc:
                render.call("frame", FILES)
            assert exc.value.status_code == 503
            assert exc.value.headers == {"Retry-After": "1"}
            assert "asset-integrity" not in str(exc.value.detail)
    assert len(calls) == 2 and sleeps == [1.0]


@pytest.mark.parametrize("response", [
    rejection(headers={"Retry-After": "1"}),  # ordinary busy
    rejection(headers={"X-Render-Reject-Reason": "other", "Retry-After": "1"}),
    rejection(headers={"X-Render-Reject-Reason": "asset-integrity"}),
    rejection(headers={**HEADER, "Retry-After": "2"}),
    rejection(headers=[("X-Render-Reject-Reason", "asset-integrity"),
                       ("X-Render-Reject-Reason", "asset-integrity"), ("Retry-After", "1")]),
    rejection(data={**BODY, "code": 422}),
    rejection(data={**BODY, "message": "Render worker busy"}),
    rejection(data={**BODY, "data": {}}),
    rejection(data={**BODY, "extra": True}),
    rejection(status=200),
    httpx.Response(503, content=b'{"code":503,"code":503,"message":"Asset transfer integrity check failed","data":null}',
                   headers={**HEADER, "Content-Type": "application/json"}),
    httpx.Response(503, content=b"x"*16385, headers={**HEADER, "Content-Type": "application/json"}),
    httpx.Response(503, content=b"not JSON", headers={**HEADER, "Content-Type": "text/plain"}),
])
def test_no_retry_on_ambiguous_malformed_overload_or_nonmatching_response(monkeypatch, response):
    _, sleeps = setup_clock(monkeypatch)
    calls = []

    def handle(request):
        calls.append(request)
        return response

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        render = transport.PostRenderClient(client, origin=ORIGIN, token=TOKEN, canonical=True)
        with pytest.raises(HTTPException):
            render.call("frame", FILES)
    assert len(calls) == 1 and not sleeps


@pytest.mark.parametrize("timeout,first_elapsed,sleep_expected", [
    (httpx.Timeout(1), 0.0, []),
    (httpx.Timeout(5), 4.0, []),
    (httpx.Timeout(None), 0.0, []),
])
def test_no_retry_without_finite_sufficient_budget(monkeypatch, timeout, first_elapsed, sleep_expected):
    elapsed, sleeps = setup_clock(monkeypatch)
    calls = []

    def handle(request):
        calls.append(request)
        elapsed[0] += first_elapsed
        return rejection()

    with httpx.Client(transport=httpx.MockTransport(handle), timeout=timeout) as client:
        render = transport.PostRenderClient(client, origin=ORIGIN, token=TOKEN, canonical=True)
        with pytest.raises(HTTPException) as exc:
            render.call("frame", FILES)
    assert exc.value.status_code == 503
    assert len(calls) == 1 and sleeps == sleep_expected


def test_no_retry_if_deadline_passes_during_wait(monkeypatch):
    elapsed, _ = setup_clock(monkeypatch)
    calls = []
    monkeypatch.setattr(transport, "sleep", lambda seconds: elapsed.__setitem__(0, 10.0))

    def handle(request):
        calls.append(request)
        return rejection()

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(HTTPException) as exc:
            transport.PostRenderClient(client, origin=ORIGIN, token=TOKEN, canonical=True).call("frame", FILES)
    assert len(calls) == 1 and exc.value.status_code == 503


@pytest.mark.parametrize("canonical,action,files", [
    (False, "frame", FILES),  # migration legacy
    (True, "demo", None),   # JSON-only request
    (True, "health", None),  # health request
])
def test_retry_excludes_noncanonical_and_nonmultipart(monkeypatch, canonical, action, files):
    _, sleeps = setup_clock(monkeypatch)
    calls = []

    def handle(request):
        calls.append(request)
        return rejection()

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        render = transport.PostRenderClient(client, origin=ORIGIN, token=TOKEN, canonical=canonical)
        with pytest.raises(HTTPException):
            render.call(action, files)
        # Surface-cut apply/derive is not an ordinary Render action; never
        # enter this retry path. The independent cut transport remains separate.
        with pytest.raises(ValueError):
            render.call("surface-cut-derive", FILES)
    assert len(calls) == 1 and not sleeps


def test_transport_exception_is_not_retried(monkeypatch):
    _, sleeps = setup_clock(monkeypatch)
    calls = []

    def handle(request):
        calls.append(request)
        raise httpx.ReadTimeout("synthetic", request=request)

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        render = transport.PostRenderClient(client, origin=ORIGIN, token=TOKEN, canonical=True)
        with pytest.raises(HTTPException) as exc:
            render.call("frame", FILES)
    assert exc.value.status_code == 503 and len(calls) == 1 and not sleeps


def test_anyio_worker_cancellation_stops_before_new_request(monkeypatch):
    waiting, release = threading.Event(), threading.Event()
    calls = []

    def pause(_):
        waiting.set()
        assert release.wait(2)

    monkeypatch.setattr(transport, "sleep", pause)

    def handle(request):
        calls.append(request)
        return rejection()

    async def run():
        with httpx.Client(transport=httpx.MockTransport(handle)) as client:
            render = transport.PostRenderClient(client, origin=ORIGIN, token=TOKEN, canonical=True)
            with anyio.CancelScope() as scope:
                async with anyio.create_task_group() as group:
                    async def cancel():
                        assert await anyio.to_thread.run_sync(lambda: waiting.wait(2))
                        scope.cancel()
                        release.set()

                    group.start_soon(cancel)
                    await anyio.to_thread.run_sync(lambda: render.call("frame", FILES))
            assert scope.cancel_called

    asyncio.run(run())
    assert len(calls) == 1


def test_mutation_owned_render_step_can_disable_integrity_retry(monkeypatch):
    _, sleeps = setup_clock(monkeypatch)
    calls = []

    def handle(request):
        calls.append(request)
        assert b"allow_integrity_retry" not in request.content
        return rejection()

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        render = transport.PostRenderClient(client, origin=ORIGIN, token=TOKEN, canonical=True)
        with pytest.raises(HTTPException) as exc:
            render.call("preview-six", FILES, allow_integrity_retry=False)
    assert exc.value.status_code == 503 and len(calls) == 1 and not sleeps