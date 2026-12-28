"""Browser FormData JSON Blob and legacy plain-field generation metadata agree."""

import hashlib
import json
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException

from workshop_api.generation_input import MultipartInput


def request_parts(source="image", filename="blob", media_type="application/json"):
    media = b"synthetic-media"
    if source == "image":
        selection = {"width": 2, "height": 2, "maskBase64": "fixture"}
    else:
        selection = {
            "propagationId": "3f837f9a-de59-460d-a899-f66be787b366",
            "width": 2,
            "height": 2,
            "frameCount": 16,
            "masks": [
                {"frameIndex": i, "ptsUs": i * 1000, "maskBase64": "fixture"} for i in range(16)
            ],
        }
    return [
        ("requestId", (None, str(uuid4()))),
        ("name", (None, "Fixture")),
        ("sourceType", (None, source)),
        ("mediaSha256", (None, hashlib.sha256(media).hexdigest())),
        ("selection", (filename, json.dumps(selection), media_type)),
        (
            "file",
            (
                "source.png" if source == "image" else "source.mp4",
                media,
                "application/octet-stream",
            ),
        ),
    ]


def parse(parts):
    request = httpx.Request("POST", "https://example.invalid/api/workbench/v1/job/create", files=parts)
    body = request.read()
    parser = MultipartInput(request.headers["Content-Type"])
    try:
        for start in range(0, len(body), 37):
            parser.feed(body[start : start + 37])
        parser.finish()
        return parser.meta
    finally:
        parser.close()


@pytest.mark.parametrize("source", ["image", "video"])
def test_browser_blob_selection_matches_legacy_field(source):
    parts = request_parts(source)
    browser = parse(parts)
    parts[4] = ("selection", (None, parts[4][1][1], "application/json"))
    legacy = parse(parts)
    assert browser.selection_sha == legacy.selection_sha
    assert browser.fingerprint == legacy.fingerprint
    assert browser.source_type == source


@pytest.mark.parametrize(
    "case",
    [
        "wrong-mime",
        "metadata-file",
        "duplicate-selection",
        "malformed-json",
        "duplicate-json-key",
        "extra-file",
    ],
)
def test_only_json_selection_blob_is_accepted(case):
    parts = request_parts()
    if case == "wrong-mime":
        parts[4] = ("selection", ("blob", parts[4][1][1], "application/octet-stream"))
    elif case == "metadata-file":
        parts[0] = ("requestId", ("blob", parts[0][1][1], "application/json"))
    elif case == "duplicate-selection":
        parts.insert(5, parts[4])
    elif case == "malformed-json":
        parts[4] = ("selection", ("blob", "{broken", "application/json"))
    elif case == "duplicate-json-key":
        parts[4] = (
            "selection",
            ("blob", '{"width":1,"width":2,"height":2,"maskBase64":"x"}', "application/json"),
        )
    else:
        parts.insert(5, ("unexpected", ("blob", "{}", "application/json")))
    with pytest.raises(HTTPException) as error:
        parse(parts)
    assert error.value.status_code == 422


@pytest.mark.parametrize("mutate", [
    lambda v: {k: x for k, x in v.items() if k != "propagationId"},
    lambda v: {**v, "propagationId": "not-a-uuid"},
    lambda v: {**v, "propagationId": "3f837f9a-de59-160d-a899-f66be787b366"},
    lambda v: {**v, "objectId": "old", "revision": 1},
    lambda v: {**v, "masks": v["masks"][:-1]},
    lambda v: {**v, "masks": [v["masks"][0]] * 16},
])
def test_new_video_selection_rejects_old_and_invalid_contract(mutate):
    parts = request_parts("video")
    payload = mutate(json.loads(parts[4][1][1]))
    parts[4] = ("selection", ("blob", json.dumps(payload), "application/json"))
    with pytest.raises(HTTPException) as error:
        parse(parts)
    assert error.value.status_code == 422
