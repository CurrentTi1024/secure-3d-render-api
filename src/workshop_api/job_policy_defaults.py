"""Shared formal-generation dispatch defaults (not interactive retry policy)."""

BUSY_BASE_SECONDS = 30
BUSY_MAX_SECONDS = 90


def busy_intervals(overrides):
    """An explicit interval is never silently clamped; only defaults may adapt.

    Preserve a DBA's valid smaller maximum even when the base row is absent or
    inactive. Both explicit rows are validated by the callers.
    """
    maximum = overrides.get("busy_max_seconds", BUSY_MAX_SECONDS)
    base = overrides.get("busy_base_seconds", BUSY_BASE_SECONDS)
    if "busy_base_seconds" not in overrides and type(maximum) is int:
        base = min(base, maximum)
    return {"busy_base_seconds": base, "busy_max_seconds": maximum}
