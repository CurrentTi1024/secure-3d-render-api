"""Stable identifiers and display names for approved library vendors."""

import re

VENDOR_PATTERN = r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$"
UNCLASSIFIED_ID = "unclassified"


def library_vendor(item):
    key = item.get("vendor")
    if not isinstance(key, str) or key == UNCLASSIFIED_ID or not re.fullmatch(VENDOR_PATTERN, key):
        return UNCLASSIFIED_ID, "Unspecified"
    label = item.get("vendorName")
    return key, label if isinstance(label, str) and label.strip() else key
