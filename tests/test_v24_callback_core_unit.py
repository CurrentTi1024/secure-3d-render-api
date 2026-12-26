"""Focused V2.4 schema, trusted peer and rolling rate unit regressions."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi import HTTPException
from starlette.datastructures import Headers

from workshop_api.v24_callback import CallbackKeys, callback_fingerprint, validate_event
from workshop_api.v24_generation_worker import admission_window


def terminal():
    return {
        **{v: str(uuid4()) for v in ("requestId", "dispatchId", "executionId")},
        "event": "succeeded",
        "files": [
            {
                "key": f"output/{i}",
                "sha256": "a" * 64,
                "bytes": 100,
                "contentType": "model/gltf-binary" if i == 0 else "image/png",
            }
            for i in range(8)
        ],
    }


def test_duplicate_distinct_metadata_fingerprint_is_order_independent():
    event = terminal()
    event["files"][2]["key"] = event["files"][1]["key"]
    event["files"][2]["sha256"] = "b" * 64
    assert validate_event(event) == "succeeded"  # semantic rejection happens after release
    assert callback_fingerprint(event) == callback_fingerprint(
        {**event, "files": list(reversed(event["files"]))}
    )
    event["files"][2] = event["files"][1].copy()
    with pytest.raises(HTTPException) as err:
        validate_event(event)
    assert err.value.status_code == 422


def test_png_limit_and_identity_precede_release():
    event = terminal()
    event["files"][1]["bytes"] = 8 * 1024**2 + 1
    with pytest.raises(HTTPException) as err:
        validate_event(event)
    assert err.value.status_code == 422


def test_private_callback_key_rejects_browser_and_duplicate_headers():
    network = CallbackKeys("test-internal", sources=("image_video",), mode="development")
    scope = {"client": ("127.0.0.1", 1234)}
    auth = {"X-API-Key": "test-internal", "X-Provider-Source": "image_video"}
    assert network.allows(scope, Headers(auth))
    assert network.allows({"client": ("192.0.2.51", 1234)}, Headers(auth))
    assert not network.allows(scope, Headers())
    assert not network.allows(scope, Headers({**auth, "X-API-Key": "wrong"}))
    assert not network.allows(scope, Headers(raw=[(b"x-api-key", b"test-internal"), (b"x-api-key", b"test-internal"), (b"x-provider-source", b"image_video")]))
    for header in ("origin", "authorization", "x-workspace-id", "x-expected-workspace-id"):
        assert not network.allows(scope, Headers({**auth, header: "127.0.0.1"}))
    with pytest.raises(ValueError):
        CallbackKeys("test-internal", mode="production")


def test_rolling_start_ledger_preserves_future_and_boundaries():
    now = datetime(2026, 12, 24, tzinfo=timezone.utc)
    stamp = int(now.timestamp() * 1000000)
    cfg = {
        "window_seconds": 60,
        "max_starts": 3,
        "admission_timestamps": [stamp - 60_000_000, stamp + 1],
    }
    assert admission_window(cfg, now) == [stamp, stamp + 1]
    assert admission_window({**cfg, "max_starts": 1}, now) is None
    assert (
        admission_window({**cfg, "rate_paused_until": now + timedelta(seconds=1)}, now) is None
    )
    assert admission_window({**cfg, "cooldown_until": now + timedelta(seconds=1)}, now) is None


@pytest.mark.parametrize("event", [[], {}, None, 1])
def test_non_string_event_is_business_validation_error(event):
    with pytest.raises(HTTPException) as err:
        validate_event({"event": event})
    assert err.value.status_code == 422
