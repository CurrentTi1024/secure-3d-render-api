"""Image2CAD processing deadline, distinct from dispatch/queue/transport timers."""

import os
import re


def configured_image_generation_timeout() -> int:
    raw = os.getenv("IMAGE_CAD_GENERATION_TIMEOUT_SECONDS", "600")
    if not re.fullmatch(r"[1-9][0-9]{0,3}", raw) or not 1 <= int(raw) <= 3600:
        raise ValueError("Invalid IMAGE_CAD_GENERATION_TIMEOUT_SECONDS.")
    return int(raw)


def first_reconcile_seconds(source_scope: str, policy: dict) -> int:
    """Observe Image2CAD at its execution budget, never declare a timeout here."""
    interval = policy["reconcile_after_seconds"]
    if source_scope == "image_video":
        return min(interval, configured_image_generation_timeout())
    return interval
