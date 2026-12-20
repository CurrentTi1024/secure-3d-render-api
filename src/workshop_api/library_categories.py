"""Robot Library categories shared by provisioning and the public catalog."""

from typing import Literal, get_args

StoredLibraryCategory = Literal["arm", "gripper", "part", "quadruped", "dexterous_hand", "tool"]
LibraryCategory = Literal[StoredLibraryCategory, "unclassified"]
UNCLASSIFIED_CATEGORY: LibraryCategory = "unclassified"
_CATEGORIES = frozenset(get_args(StoredLibraryCategory))


def library_category(asset) -> LibraryCategory:
    value = asset.get("category")
    return value if isinstance(value, str) and value in _CATEGORIES else UNCLASSIFIED_CATEGORY
