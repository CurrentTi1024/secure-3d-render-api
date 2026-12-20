"""Project-scoped Robot Library taxonomy and stable display labels."""

import hashlib
import re
import unicodedata
from typing import Literal

from fastapi import HTTPException

from .library_categories import UNCLASSIFIED_CATEGORY
from .vendor_metadata import UNCLASSIFIED_ID, library_vendor

TaxonomyKind = Literal["vendor", "category"]
MAX_LABEL_LENGTH = 80
MAX_OPTIONS_PER_KIND = 256
BUILTIN_CATEGORIES = {
    "arm": "Robot arms",
    "gripper": "Grippers",
    "tool": "End effectors",
    "dexterous_hand": "Dexterous hands",
    "quadruped": "Quadrupeds",
    "part": "Parts",
}
_RESERVED_LABELS = {"unclassified", "unspecified", "未分類", "未分类"}


def search_key(value):
    return " ".join(unicodedata.normalize("NFKC", value).split()).casefold()


def registered(state, kind):
    return state.get("libraryTaxonomy", {}).get(kind, {})


def category_choices(state, public=True):
    choices = {**BUILTIN_CATEGORIES, **registered(state, "category")}
    if public:
        choices[UNCLASSIFIED_CATEGORY] = "Unclassified"
    return choices


def vendor_choices(state, public=True):
    choices = dict(registered(state, "vendor"))
    for item in reversed(state["assets"]):
        if item["source"] != "library" or item.get("deleted") or item.get("componentOnly"):
            continue
        ident, label = library_vendor(item)
        if public or ident != UNCLASSIFIED_ID:
            choices.setdefault(ident, label)
    return choices


def option_rows(choices, *, preserve_builtin_order=False):
    def sort_key(ident):
        if preserve_builtin_order and ident in BUILTIN_CATEGORIES:
            return (0, tuple(BUILTIN_CATEGORIES).index(ident), "", ident)
        return (2 if ident == UNCLASSIFIED_ID else 1, 0, search_key(choices[ident]), ident)

    return [{"id": ident, "name": choices[ident]} for ident in sorted(choices, key=sort_key)]


def _stable_id(kind, label, used):
    normalized = search_key(label)
    ascii_text = unicodedata.normalize("NFKD", normalized).encode("ascii", "ignore").decode()
    stem = re.sub(r"[^a-z0-9]+", "-", ascii_text).strip("-")
    hash_part = hashlib.sha256(normalized.encode()).hexdigest()[:16]
    prefix = "custom-" if kind == "category" else ""
    body = stem[: 64 - len(prefix)].rstrip("-") or hash_part
    value = prefix + body
    if value in used or value == UNCLASSIFIED_ID:
        body = stem[: 63 - len(prefix) - len(hash_part)].rstrip("-")
        value = prefix + (body + "-" if body else "") + hash_part
    if value in used or value == UNCLASSIFIED_ID:
        raise HTTPException(409, "This library option identifier is already in use.")
    return value


def create_option(state, kind, value):
    label = unicodedata.normalize("NFKC", value).strip()
    if not label.isprintable():
        raise HTTPException(422, "Enter a valid library option name.")
    label = " ".join(label.split())
    normalized = search_key(label)
    if not 1 <= len(label) <= MAX_LABEL_LENGTH or normalized in _RESERVED_LABELS:
        raise HTTPException(422, "Enter a valid library option name.")
    choices = category_choices(state, public=False) if kind == "category" else vendor_choices(
        state, public=False
    )
    for ident, current in choices.items():
        if normalized == search_key(current) or (
            kind == "category" and ident in BUILTIN_CATEGORIES and normalized == ident
        ):
            return {"id": ident, "name": current}
    options = state.setdefault("libraryTaxonomy", {}).setdefault(kind, {})
    if len(options) >= MAX_OPTIONS_PER_KIND:
        raise HTTPException(409, "The project library option limit has been reached.")
    ident = _stable_id(kind, label, choices)
    options[ident] = label
    return {"id": ident, "name": label}
