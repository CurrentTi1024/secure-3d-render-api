"""Operator-managed write freeze shared by API transactions and queue admission."""
from fastapi import HTTPException
from sqlalchemy import text

POLICY_GROUP = "workbench_policy"


async def global_read_only(session, *, lock=False):
    value = await session.scalar(text("""
        SELECT config_value = 'true'::jsonb FROM workbench.common_configs
        WHERE config_group='workbench_policy' AND config_key='global_read_only' AND is_active AND jsonb_typeof(config_value)='boolean'
    """ + (" FOR SHARE" if lock else "")), {})
    # Missing/malformed policy must not silently reopen writes.
    return value is not False


async def require_site_writable(session):
    if await global_read_only(session, lock=True):
        raise HTTPException(403, "The workshop is read-only.")
