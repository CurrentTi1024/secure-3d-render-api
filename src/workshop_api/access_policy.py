"""Operator-managed write freeze shared by API transactions and queue admission."""
from fastapi import HTTPException
from sqlalchemy import text

POLICY_GROUP = "workshop_policy"


async def global_read_only(session, *, lock=False):
    value = await session.scalar(text("""
        SELECT (value_json->>'readOnly')::boolean FROM workbench.common_configs
        WHERE config_group='workshop_policy' AND config_key='read_only' AND deleted_at IS NULL
    """ + (" FOR SHARE" if lock else "")), {})
    # Missing/malformed policy must not silently reopen writes.
    return value is not False


async def require_site_writable(session):
    if await global_read_only(session, lock=True):
        raise HTTPException(403, "The workshop is read-only.")
