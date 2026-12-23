"""Shared view names and verified-manifest availability for v2.4."""

ORTHOGONAL_VIEWS = ("front", "back", "left", "right", "top", "bottom")
PREVIEW_VIEWS = (*ORTHOGONAL_VIEWS, "iso")


def available_views(manifest, preview_keys):
    """List only committed matching preview descriptors, never allocated keys alone."""
    if not isinstance(manifest, dict) or not isinstance(preview_keys, dict):
        return []
    result = []
    for view in PREVIEW_VIEWS:
        key = preview_keys.get(view)
        desc = manifest.get(view)
        if (
            isinstance(key, str)
            and key
            and isinstance(desc, dict)
            and desc.get("key") == key
            and desc.get("contentType") == "image/png"
        ):
            result.append(view)
    return result
