"""Validate existing VTK camera axes expressed in the selected mount's frame."""

import math

from fastapi import HTTPException


def _axis(value):
    return (isinstance(value, list) and len(value) == 3
            and all(type(x) in (int, float) and -1.0001 <= x <= 1.0001 for x in value)
            and math.isclose(sum(x*x for x in value), 1.0, abs_tol=1e-5))


def verified_drag_basis(result, *, instances, selected, points):
    """Require both local axes only for a known attached frame, not measurement."""
    invalid = HTTPException(502, "Render returned invalid attachment drag axes.")
    if "distance" in result:
        if len(points) != 2:
            raise invalid
        return {}
    actual = result.get("selected")
    known = {item.id: item for item in instances}
    if actual and (not isinstance(actual, str) or actual not in known):
        raise invalid
    if selected and not points and actual != selected:
        raise invalid
    right, up = result.get("localRight"), result.get("localUp")
    attached = bool(actual and known[actual].parentId)
    if not attached:
        if right is not None or up is not None:
            raise invalid
        return {}
    if not _axis(right) or not _axis(up) or not math.isclose(
        sum(x*y for x, y in zip(right, up, strict=True)), 0.0, abs_tol=1e-5,
    ):
        raise invalid
    return {"localRight": right, "localUp": up}
