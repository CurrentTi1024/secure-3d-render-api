from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from workshop_api.assembly_drag_basis import verified_drag_basis


def test_only_selected_attachment_may_return_rigid_orthonormal_axes():
    nodes = [SimpleNamespace(id="child", parentId="arm"), SimpleNamespace(id="arm", parentId=None)]
    options = {"instances": nodes, "selected": "child", "points": ()}
    good = {"localRight": [1, 0, 0], "localUp": [0, 1, 0]}
    assert verified_drag_basis({"selected": "child", **good}, **options) == good
    for bad in ({"selected": "child"}, {"selected": "arm", **good},
                {"selected": "child", **good, "localUp": [1, 0, 0]},
                {"selected": "child", **good, "localUp": [0, float("nan"), 0]},
                {"distance": 1}):
        with pytest.raises(HTTPException) as failure:
            verified_drag_basis(bad, **options)
        assert failure.value.status_code == 502
