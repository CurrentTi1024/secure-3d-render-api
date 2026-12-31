import pytest
from fastapi import HTTPException
from test_v24_render_strict_transport import frame

from workshop_api.mount_points import recommended_mounts
from workshop_api.platform.metadata import _rig_meta
from workshop_api.render_response import validate_render_data
from workshop_api.robot_library_import import _rig


def test_legacy_metadata_and_new_rig_hints():
    legacy = {"links": ["base", "flange", "fanuc_flange", "tool0"], "controls": []}
    expected = [{"linkId": "flange", "kind": "flange"}]
    assert recommended_mounts(legacy["links"]) == expected
    assert _rig_meta(legacy, {})["mountPoints"] == expected
    assert validate_render_data("rig", legacy, strict=True) == legacy
    assert _rig(legacy) == legacy
    assert _rig_meta(None, {})["mountPoints"] == []


@pytest.mark.parametrize("links,expected", [
    (["base", "flange", "tool0"], [("flange", "flange")]),
    (["flange", "fanuc_flange", "ee_link"], [("flange", "flange")]),
    (["base", "left_flange", "right_flange"], [("left_flange", "left_flange"),
                                               ("right_flange", "right_flange")]),
    (["a::flange", "b::flange"], []),
    (["tcp", "ee_link", "wrist_3_link"], []),
    (["flange", "left_flange"], []),
    (["robot::flange", "robot::tool0"], [("robot::flange", "flange")]),
])
def test_mount_hints(links, expected):
    result = recommended_mounts(links)
    assert [(point["linkId"], point["kind"]) for point in result] == expected


def test_pose_is_additive_bounded_and_selected():
    valid = {**frame(), "selected": "tool", "selectedWorldPose": {
        "positionMm": [10, 20, 30], "rotationDeg": [-180, 25, 0]}}
    assert validate_render_data("frame", valid, point_count=0, strict=True) == valid
    for patch in ({"selected": ""}, {"selectedWorldPose": {"positionMm": [10, 20, 30]}},
                  {"selectedWorldPose": {"positionMm": [True, 20, 30], "rotationDeg": [0, 0, 0]}},
                  {"selectedWorldPose": {"positionMm": [10, 20, 30], "rotationDeg": [181, 0, 0]}}):
        with pytest.raises(HTTPException):
            validate_render_data("frame", valid | patch, point_count=0, strict=True)


def test_pose_matches_current_selected_instance_not_another_scene_member():
    valid = {**frame(), "selected": "tool", "selectedWorldPose": {
        "positionMm": [10, 20, 30], "rotationDeg": [0, 25, 0]}}
    options = {"selected": "tool", "nodes": [{"id": "tool"}, {"id": "other"}]}
    assert validate_render_data("frame", valid, point_count=0, strict=True, options=options) == valid
    for strict in (True, False):
        with pytest.raises(HTTPException):
            validate_render_data("frame", valid, point_count=0, strict=strict,
                                 options={**options, "selected": "other"})
