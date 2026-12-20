"""Robot Library categories shared by provisioning and the public catalog."""

from typing import Literal, get_args

StoredLibraryCategory = Literal["arm", "gripper", "part", "quadruped", "dexterous_hand", "tool"]
LibraryCategory = Literal[StoredLibraryCategory, "unclassified"]
UNCLASSIFIED_CATEGORY: LibraryCategory = "unclassified"
_CATEGORIES = frozenset(get_args(StoredLibraryCategory))


def library_category(asset, custom=None) -> str:
    value = asset.get("category")
    if isinstance(value, str) and (value in _CATEGORIES or value in (custom or {})):
        return value
    return UNCLASSIFIED_CATEGORY
