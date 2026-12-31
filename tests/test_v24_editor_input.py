"""Stage3 public editor request validation; no native or database needed."""

from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from workshop_api.platform.editor import Frame, _check_frame_input, _scene_check


def frame(**changes):
    return Frame.model_validate(
        {
            "frameSeq": 1,
            "scene": {
                "instances": [{"id": "asset", "assetId": str(uuid4()), "assetRevision": 0}]
            },
            **changes,
        }
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"draftId": str(uuid4())},
        {"draftRevision": 0},
        {"points": [[0.5, 0.5]]},
        {"points": [[0.5, 0.5]], "spanMm": 1},
        {"points": [[1.1, 0.2]], "spanMm": 1, "centerMm": [0, 0, 0]},
        {"points": [[0.5, 0.5]], "spanMm": 1, "centerMm": [0, 0, 0], "exactDisplay": True},
        {"selected": "other"},
        {"spanMm": 0.001},
        {"centerMm": [10_000_001, 0, 0]},
    ],
)
def test_reject_invalid_camera_or_selection(changes):
    with pytest.raises(HTTPException) as exc:
        _check_frame_input(frame(**changes))
    assert exc.value.status_code == 422


def test_replay_camera_bound_and_display_mode():
    _check_frame_input(frame(exactDisplay=True))
    _check_frame_input(
        frame(
            points=[[0, 0], [1, 1]],
            spanMm=10_000_000,
            centerMm=[10_000_000, -10_000_000, 0],
            draftId=str(uuid4()),
            draftRevision=0,
            selected="asset",
        )
    )


def test_float_coercion_rejected():
    for body in [{"spanMm": "1"}, {"spanMm": True}, {"points": [[True, 1]]}]:
        with pytest.raises(ValidationError):
            frame(**body)


def test_invalid_scene_cycle_or_native_names():
    scene = frame().scene
    scene.instances[0].parentId = "asset"
    scene.instances[0].linkId = "tip"
    with pytest.raises(HTTPException):
        _scene_check(scene)
    scene.instances[0].parentId = None
    scene.instances[0].linkId = None
    scene.instances[0].joints = {"bad\nname": 0}
    with pytest.raises(HTTPException):
        _scene_check(scene)

def test_viewport_budget():
    with pytest.raises(HTTPException) as exc:
        _check_frame_input(frame(viewport=[1000, 701]))
    assert exc.value.status_code == 422


@pytest.mark.parametrize("viewport", [[64.0, 100], [True, 100], ["640", 100], [640], [63, 100], [1601, 64]])
def test_viewport_requires_two_strict_integers(viewport):
    with pytest.raises(ValidationError):
        frame(viewport=viewport)


def test_viewport_replay():
    _check_frame_input(frame(viewport=[400, 1000], points=[[.5, .5]], spanMm=50, centerMm=[0, 0, 0]))
    assert frame().viewport == (1000, 700)

def test_existing_catalog_native_name_length_works_in_editor():
    from workshop_api.platform.editor import Scene

    native_link = "long_native_link_" + "連" * 238
    native_joint = "joint_" + "節" * 249
    scene = Scene.model_validate({"instances": [
        {"id": "parent", "assetId": str(uuid4()), "assetRevision": 0,
         "joints": {native_joint: 1.0}},
        {"id": "attached", "assetId": str(uuid4()), "assetRevision": 0,
         "parentId": "parent", "linkId": native_link},
    ]})
    assert len(native_link) == len(native_joint) == 255
    _scene_check(scene)
    scene.instances[0].joints = {native_joint + "X": 1.0}
    with pytest.raises(HTTPException):
        _scene_check(scene)
    with pytest.raises(ValidationError):
        Scene.model_validate({"instances": [
            {"id": "parent", "assetId": str(uuid4()), "assetRevision": 0},
            {"id": "attached", "assetId": str(uuid4()), "assetRevision": 0,
             "parentId": "parent", "linkId": native_link + "X"},
        ]})


def test_scene_cap_accepts_24_and_rejects_25_independent_of_source_count():
    from workshop_api.platform.editor import Scene
    from workshop_api.render_request import MAX_SCENE_INSTANCES

    assert MAX_SCENE_INSTANCES == 24
    shared = str(uuid4())
    for repeated in (True, False):
        instances = [{"id": f"model{i}", "assetId": shared if repeated else str(uuid4()),
                      "assetRevision": 0} for i in range(MAX_SCENE_INSTANCES)]
        _scene_check(Scene.model_validate({"instances": instances}))
        with pytest.raises(ValidationError):
            Scene.model_validate({"instances": instances + [
                {"id":"extra","assetId":shared,"assetRevision":0}
            ]})


def test_detail_preview_explicit_unselected_display_only():
    _check_frame_input(frame(viewport=[1600, 1120], detailPreview=True))
    for kwargs in (
        {"viewport": [1600, 1120]},
        {"viewport": [1600, 1120], "detailPreview": True, "selected": "asset"},
        {"viewport": [1600, 1120], "detailPreview": True, "points": [[.5, .5]]},
        {"viewport": [1600, 1120], "detailPreview": True, "exactDisplay": True},
        {"viewport": [1600, 1200], "detailPreview": True},
    ):
        with pytest.raises(HTTPException) as exc:
            _check_frame_input(frame(**kwargs))
        assert exc.value.status_code == 422
