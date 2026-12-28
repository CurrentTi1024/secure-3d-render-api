"""Display-only Render budget response validation and exact-capacity semantics."""

import pytest
from fastapi import HTTPException

from workshop_api.render_client_v1 import error_payload
from workshop_api.render_response import validate_render_data


def payload(**changes):
    out = {
        "image": "iVBORw0KGgoAAAA",
        "approximate": True,
        "originalTriangles": 2_000_000,
        "renderedTriangles": 900_000,
    }
    out.update(changes)
    return out


def test_valid_proxy_frame_and_preview():
    assert validate_render_data("frame", payload(), interaction_proxy=True)["approximate"]
    exact = {"image": "iVBORw0KGgoAAAA"}
    assert validate_render_data("frame", exact) == exact
    display = {
        "views": {},
        "approximate": True,
        "originalTriangles": 1_280_000,
        "renderedTriangles": 750_000,
        "dimensionsMm": [100, 200, 300],
    }
    assert validate_render_data("preview-six", display, interaction_proxy=True) == display


@pytest.mark.parametrize(
    "changes",
    [
        {"approximate": False},
        {"approximate": 1},
        {"originalTriangles": 3_000_001},
        {"originalTriangles": True},
        {"renderedTriangles": 1_000_001},
        {"renderedTriangles": 0},
        {"renderedTriangles": 2.5},
        {"originalTriangles": 900_000, "renderedTriangles": 900_000},
        {"distance": 100.0},
        {"originalTriangles": 10, "renderedTriangles": 11},
    ],
)
def test_invalid_proxy_counts_or_measurement(changes):
    with pytest.raises(HTTPException) as e:
        validate_render_data("frame", payload(**changes), interaction_proxy=True)
    assert e.value.status_code == 502


def test_exact_response_cannot_claim_proxy_or_missing_markers():
    with pytest.raises(HTTPException):
        validate_render_data("frame", payload())
    with pytest.raises(HTTPException):
        validate_render_data("frame", {"image": "iVBORw0KGgoAAA"}, interaction_proxy=True)
    with pytest.raises(HTTPException):
        validate_render_data(
            "preview-six",
            {
                "views": {},
                "approximate": True,
                "originalTriangles": 2_000_000,
                "renderedTriangles": 600_000,
                "dimensionsMm": [100, float("nan"), 300],
            },
            interaction_proxy=True,
        )


def test_allowlisted_capacity_errors_are_not_generic_or_raw_internal_strings():
    for message in (
        "Triangle budget exceeded",
        "Scene triangle budget exceeded",
        "Derived GLB exceeds 32 MiB limit",
        "Display proxy sampled surface drift exceeds tolerance",
    ):
        error = error_payload(422, message)
        assert error.status_code == 422 and error.detail == message
    assert (
        error_payload(422, "internal file D:\\secret\\foo.glb").detail
        == "Unsupported model or scene."
    )


def test_exact_save_capacity_fallback_is_specific_to_known_budget_limits():
    from workshop_api.platform.editor import exact_capacity, exact_resize_fallback

    for known in ("Scene triangle budget exceeded", "GLB decoded preview exceeds the safe rendering resource budget."):
        assert exact_capacity(error_payload(422, known))
    for rejected in ("GLB extension data or its fallback geometry is invalid.",
                     "GLB requires an extension without a supported preview decoder.",
                     "GLB is not a complete binary glTF 2.0 model.",
                     "Unsupported model or scene."):
        assert not exact_capacity(error_payload(422, rejected))
    assert not exact_capacity(HTTPException(502, "GLB decoded preview exceeds the safe rendering resource budget."))

    material = error_payload(422, "GLB exact resize would discard original material data.")
    assert exact_resize_fallback(material) and not exact_capacity(material)
    assert not exact_resize_fallback(error_payload(422, "GLB extension data or its fallback geometry is invalid."))
