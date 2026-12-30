"""DBA-managed operational settings. Deployment capabilities and transport
ceilings remain separate; these settings never grant identity or capacity.
"""
import logging

from fastapi import HTTPException
from sqlalchemy import text

LOG = logging.getLogger(__name__)

GENERATION_TIMEOUTS = {
    "image_generation_timeout_seconds": (600, 3600),
    "text_generation_timeout_seconds": (900, 3600),
    "delivery_timeout_seconds": (120, 3600),
    "reconcile_grace_seconds": (60, 300),
}
JOB_TIMINGS = {
    **GENERATION_TIMEOUTS,
    "prompt_check_timeout_seconds": (300, 900),
    "interactive_retry_base_seconds": (10, 30),
}
EDITOR_TIMINGS = {
    "editor_frame_timeout_seconds": (60, 300),
    "editor_save_timeout_seconds": (90, 300),
}


async def _read(conn, group, keys, *, lock=False):
    result = await conn.execute(
        text("""
            SELECT config_key,config_value FROM workbench.common_configs
            WHERE config_group=:group AND config_key=ANY(CAST(:keys AS text[])) AND is_active
            ORDER BY config_key
        """ + (" FOR SHARE" if lock else "")),
        {"group": group, "keys": list(keys)},
    )
    return {r["config_key"]: r["config_value"] for r in result.mappings().all()}


async def read_seconds(conn, group, limits, *, lock=False, fractional=False):
    values = await _read(conn, group, limits, lock=lock)
    numeric = (int, float) if fractional else (int,)
    if set(values) != set(limits) or any(
        type(values[k]) not in numeric or not 1 <= values[k] <= limits[k][1]
        for k in limits
    ):
        raise HTTPException(503, "Runtime timing policy is unavailable or invalid.")
    return values


async def read_generation_timeouts(conn, source_scope, *, lock=False):
    if source_scope not in ("image_video", "text"):
        raise ValueError("Unknown generation scope.")
    source_key = "image_generation_timeout_seconds" if source_scope == "image_video" else "text_generation_timeout_seconds"
    # A source-specific invalid setting must not stop unrelated generation.
    required = {k: GENERATION_TIMEOUTS[k] for k in (source_key, "delivery_timeout_seconds", "reconcile_grace_seconds")}
    return await read_seconds(conn, "job_policy", required, lock=lock)


async def generation_timing_available(conn, source_scope):
    try:
        await read_generation_timeouts(conn, source_scope)
        return True
    except HTTPException:
        return False


async def read_prompt_check_timeout(conn):
    key = "prompt_check_timeout_seconds"
    values = await read_seconds(conn, "job_policy", {key: JOB_TIMINGS[key]})
    return values[key]


async def read_interactive_retry_base(conn):
    key = "interactive_retry_base_seconds"
    values = await _read(conn, "job_policy", (key,))
    value = values.get(key)
    # Preserve access to unrelated pages when a browser retry policy is
    # absent or invalid; retry count stays capped and the safe old default
    # is used until the DBA fixes the row.
    if type(value) is int and 1 <= value <= JOB_TIMINGS[key][1]:
        return value
    LOG.warning("Interactive retry policy is missing or invalid; using the existing 10 second fallback.")
    return JOB_TIMINGS[key][0]


async def read_editor_timeout(conn, *, foreground):
    key = "editor_save_timeout_seconds" if foreground else "editor_frame_timeout_seconds"
    values = await read_seconds(conn, "workbench_policy", {key: EDITOR_TIMINGS[key]}, fractional=True)
    return values[key]


async def feature_enabled(conn, key, capability, *, lock=False):
    if not capability:
        return False
    # Missing, inactive or malformed flag disables that feature; other unrelated
    # actions remain available. DB can never override a deployment capability.
    return (await _read(conn, "workbench_policy", (key,), lock=lock)).get(key) is True
