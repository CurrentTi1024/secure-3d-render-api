"""Wire recipe helpers shared by API validation, transport and durable intent replay."""

import math
import re

PRISM_ALGORITHM = "surface-prism-v2"
ORTHO = ("front", "back", "left", "right", "top", "bottom")
REVIEW_VIEWS = (*ORTHO, "iso")
MAX_POLYGON_POINTS = 64
MIN_DEPTH_MM = 0.1
MAX_DEPTH_MM = 40_000
SHA = re.compile(r"^[a-f0-9]{64}$")
PRISM_FIELDS = {"selectionView", "projectionId", "selection", "depthMm", "through"}


def finite_number(value, minimum, maximum):
    # Comparisons before isfinite avoid converting arbitrarily large Python integers.
    return type(value) in (int, float) and minimum <= value <= maximum and math.isfinite(value)


def sha256_string(value):
    return type(value) is str and SHA.fullmatch(value) is not None


def _point(value):
    return (
        type(value) is list
        and len(value) == 2
        and all(finite_number(v, 0, 1) for v in value)
    )


def _orientation(a, b, c):
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _on_segment(a, b, c):
    return (min(a[0], b[0]) <= c[0] <= max(a[0], b[0])
            and min(a[1], b[1]) <= c[1] <= max(a[1], b[1]))


def _intersects(a, b, c, d):
    x, y = _orientation(a, b, c), _orientation(a, b, d)
    z, w = _orientation(c, d, a), _orientation(c, d, b)
    return (
        ((x > 0 > y or y > 0 > x) and (z > 0 > w or w > 0 > z))
        or (x == 0 and _on_segment(a, b, c))
        or (y == 0 and _on_segment(a, b, d))
        or (z == 0 and _on_segment(c, d, a))
        or (w == 0 and _on_segment(c, d, b))
    )


def valid_selection(selection):
    if type(selection) is not dict:
        return False
    shape = selection.get("shape")
    if shape in ("rectangle", "ellipse"):
        if set(selection) != {"shape", "bbox"}:
            return False
        box = selection["bbox"]
        return (
            type(box) is list
            and len(box) == 4
            and all(finite_number(v, 0, 1) for v in box)
            and box[0] < box[2]
            and box[1] < box[3]
        )
    if shape != "polygon" or set(selection) != {"shape", "points"}:
        return False
    points = selection["points"]
    if (type(points) is not list or not 3 <= len(points) <= MAX_POLYGON_POINTS
            or not all(_point(p) for p in points)
            or len({tuple(p) for p in points}) != len(points)):
        return False
    # At most 64 points; preflight obvious invalid outlines before any native call.
    # Render is authoritative for tolerance, physical extent and triangulation.
    count = len(points)
    for i in range(count):
        if _orientation(points[i - 1], points[i], points[(i + 1) % count]) == 0:
            return False
        for j in range(i + 2, count):
            if i == 0 and j == count - 1:
                continue
            if _intersects(points[i], points[(i + 1) % count],
                           points[j], points[(j + 1) % count]):
                return False
    origin = points[0]
    area2 = math.fsum(_orientation(origin, points[i], points[i + 1])
                      for i in range(1, count - 1))
    return area2 != 0


def valid_prism_fields(fields):
    return (
        type(fields) is dict
        and set(fields) == PRISM_FIELDS
        and fields["selectionView"] in ORTHO
        and sha256_string(fields["projectionId"])
        and valid_selection(fields["selection"])
        and finite_number(fields["depthMm"], MIN_DEPTH_MM, MAX_DEPTH_MM)
        and type(fields["through"]) is bool
    )
