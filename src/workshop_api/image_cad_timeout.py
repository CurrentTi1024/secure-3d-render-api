"""Persist absolute Workbench deadlines per admitted generation attempt."""

import os
import re
from datetime import datetime, timedelta


def _seconds(name, default, maximum=3600):
    raw = os.getenv(name, str(default))
    if not re.fullmatch(r"[1-9][0-9]{0,3}", raw) or not 1 <= int(raw) <= maximum:
        raise ValueError(f"Invalid {name}.")
    return int(raw)


def configured_image_generation_timeout():
    return _seconds("IMAGE_CAD_GENERATION_TIMEOUT_SECONDS", 600)


def configured_text_generation_timeout():
    return _seconds("TEXT_CAD_GENERATION_TIMEOUT_SECONDS", 900)


def configured_delivery_timeout():
    return _seconds("GENERATION_DELIVERY_TIMEOUT_SECONDS", 120)


def configured_reconcile_grace():
    return _seconds("GENERATION_RECONCILE_GRACE_SECONDS", 60, 300)


def validate_generation_timeouts():
    configured_image_generation_timeout()
    configured_text_generation_timeout()
    configured_delivery_timeout()
    configured_reconcile_grace()


def generation_timeout_seconds(source_scope):
    # The source deadline is authoritative, not the dispatch or queue clock.
    return configured_image_generation_timeout() if source_scope == "image_video" else configured_text_generation_timeout()


def as_time(value):
    return datetime.fromisoformat(value)


def attempt_timing(attempt, source_scope, *, policy=None):
    ledger = attempt["callback_receipt"]
    if "timing" in ledger:
        return dict(ledger["timing"])
    # Existing in-flight rows recover from the original claim clock, never from
    # restart time. Existing granted rows already have authoritative claimed_at.
    started = attempt["claimed_at"]
    # Only legacy rows without a recorded ledger may use the original env
    # policy. New claim passes a DB snapshot explicitly.
    seconds = (
        policy["image_generation_timeout_seconds" if source_scope == "image_video" else "text_generation_timeout_seconds"]
        if policy is not None else generation_timeout_seconds(source_scope)
    )
    deadline = started + timedelta(seconds=seconds)
    timing = {
        "generationDeadlineAt": deadline.isoformat(),
        "deadlineAt": deadline.isoformat(),
        "graceSeconds": policy["reconcile_grace_seconds"] if policy is not None else configured_reconcile_grace(),
        "deliverySeconds": policy["delivery_timeout_seconds"] if policy is not None else configured_delivery_timeout(),
    }
    if attempt.get("released_at") is not None:
        timing = delivery_timing(timing, attempt["released_at"])
    return timing


def delivery_timing(timing, now):
    deadline = min(as_time(timing["deadlineAt"]), now + timedelta(seconds=timing["deliverySeconds"]))
    return {**timing, "deadlineAt": deadline.isoformat()}


def close_at(timing):
    return as_time(timing["deadlineAt"]) + timedelta(seconds=timing["graceSeconds"])


def verify_deadline(timing, started):
    return as_time(timing["verifyDeadlineAt"]) if "verifyDeadlineAt" in timing else started + timedelta(seconds=timing["deliverySeconds"])
