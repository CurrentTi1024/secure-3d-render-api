"""DBA-managed operational settings. Deployment capabilities and transport
ceilings remain separate; these settings never grant identity or capacity.
"""
import logging

from fastapi import HTTPException
from sqlalchemy import text

LOG = logging.getLogger(__name__)

# Upper bounds are existing operational safety boundaries only.
# Initial values live in the migration/DB, not runtime fallback constants.
GENERATION_TIMEOUTS = {
    "image_generation_timeout_seconds": 3600,
    "text_generation_timeout_seconds": 3600,
    "delivery_timeout_seconds": 3600,
    "reconcile_grace_seconds": 300,
}
JOB_TIMINGS = {
    "prompt_check_timeout_seconds": 900,
    "interactive_retry_base_seconds": 30,
}
EDITOR_TIMINGS = {
    "editor_frame_timeout_seconds": 300,
    "editor_save_timeout_seconds": 300,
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
        type(values[k]) not in numeric or not 1 <= values[k] <= limits[k]
        for k in limits
    ):
        raise HTTPException(503, "Runtime timing policy is unavailable or invalid.")
    return values


async def read_formal_rows(conn, source_scope, *, lock=False):
    if source_scope not in ("image_video", "text"):
        raise ValueError("Unknown generation scope.")
    result = await conn.execute(text("""
        SELECT * FROM workbench.job_runtime_config
        WHERE scope IN ('global', :scope)
        ORDER BY CASE WHEN scope='global' THEN 0 ELSE 1 END
    """ + (" FOR SHARE" if lock else "")), {"scope": source_scope})
    rows = {r["scope"]: r for r in result.mappings().all()}
    if set(rows) != {"global", source_scope}:
        raise HTTPException(503, "Generation runtime configuration is unavailable.")
    return rows["global"], rows[source_scope]


async def read_generation_timeouts(conn, source_scope, *, lock=False):
    shared, source = await read_formal_rows(conn, source_scope, lock=lock)
    source_key = "image_generation_timeout_seconds" if source_scope == "image_video" else "text_generation_timeout_seconds"
    values = {source_key: source["generation_timeout_seconds"],
              "delivery_timeout_seconds": shared["delivery_timeout_seconds"],
              "reconcile_grace_seconds": shared["reconcile_grace_seconds"]}
    if any(type(v) is not int or not 1 <= v <= GENERATION_TIMEOUTS[k]
           for k, v in values.items()):
        raise HTTPException(503, "Runtime timing policy is unavailable or invalid.")
    return values


async def generation_timing_available(conn, source_scope):
    try:
        await read_generation_timeouts(conn, source_scope)
        return True
    except HTTPException:
        return False


async def read_prompt_check_timeout(conn):
    key = "prompt_check_timeout_seconds"
    values = await read_seconds(conn, "workbench_policy", {key: JOB_TIMINGS[key]})
    return values[key]


async def read_interactive_retry_base(conn):
    key = "interactive_retry_base_seconds"
    values = await _read(conn, "workbench_policy", (key,))
    value = values.get(key)
    # Keep unrelated pages available, but never substitute an unseen
    # business value when the DBA policy is absent or invalid.
    if type(value) is int and 1 <= value <= JOB_TIMINGS[key]:
        return value
    LOG.warning("Interactive retry policy is missing or invalid; interactive retries are unavailable.")
    return None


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


async def read_browser_transport_limits(conn):
    """Report effective per-request transport windows, never a second business timeout.

    The backend owns processing deadlines. Additional time is transport/storage
    headroom only. An invalid individual DB row is null, not a wider fallback.
    """
    job = await _read(conn, "workbench_policy", ("prompt_check_timeout_seconds",))
    editor = await _read(conn, "workbench_policy", EDITOR_TIMINGS)

    def budget(values, key, policies, grace, *, fractional=False):
        value = values.get(key)
        numeric = (int, float) if fractional else (int,)
        if type(value) not in numeric or not 1 <= value <= policies[key]:
            return None
        return int((value + grace) * 1000)

    return {
        "promptCheckTimeoutMs": budget(job, "prompt_check_timeout_seconds", JOB_TIMINGS, 90),
        "editorFrameTimeoutMs": budget(editor, "editor_frame_timeout_seconds", EDITOR_TIMINGS, 15, fractional=True),
        "editorSaveTimeoutMs": budget(editor, "editor_save_timeout_seconds", EDITOR_TIMINGS, 150, fractional=True),
    }
