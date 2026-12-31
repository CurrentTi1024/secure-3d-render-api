"""Restricted operations CLI for positively confirmed stopped generation executions.

Deployment IAM must restrict invocation and audit the operator; there is no HTTP route.
Never use this command merely because a lease expired or a Pod is unready.
"""

import argparse
import asyncio
import re
from uuid import UUID

from .bootstrap import database, storage
from .generation_input import strict_json
from .generation_service import row
from .v24_callback import SOURCE_SCOPES, TERMINAL, apply_callback, validate_event


async def resolve(
    db,
    objects,
    request_id,
    dispatch_id,
    execution_id,
    *,
    operator,
    evidence_id,
    source_scope="image_video",
):
    """Read exact assigned receipt first. If absent, caller must have independently
    confirmed old execution and all writes have stopped; transaction rechecks identity."""
    if source_scope not in SOURCE_SCOPES:
        raise ValueError("Validated source scope is required.")
    if any(
        not isinstance(v, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}", v)
        for v in (operator, evidence_id)
    ):
        raise ValueError("Validated operator and evidence identifier required.")
    request_id, dispatch_id, execution_id = (
        UUID(str(v)) for v in (request_id, dispatch_id, execution_id)
    )
    async with db.transaction() as c:
        current = await row(
            c,
            """SELECT e.id,e.dispatch_id,e.execution_id,e.reserved_output_keys->>'receiptKey' receipt_key,a.bucket
            FROM workbench.job_execute_log e JOIN workbench.assets a ON a.attempt_id=e.id
            JOIN workbench.generation_jobs j ON j.id=e.job_id
            JOIN workbench.job_runtime_config cfg ON cfg.scope=:source
            WHERE e.id=:id
              AND (CASE WHEN j.source_type='text' THEN 'text' ELSE 'image_video' END)=:source""",
            id=request_id,
            source=source_scope,
        )
    if (
        not current
        or current["dispatch_id"] != dispatch_id
        or current["execution_id"] != execution_id
        or not current["receipt_key"]
    ):
        raise ValueError("No matching authorized attempt.")
    ids = {
        "requestId": str(request_id),
        "dispatchId": str(dispatch_id),
        "executionId": str(execution_id),
    }
    try:
        receipt = await objects.get(current["bucket"], current["receipt_key"], 64 * 1024)
    except FileNotFoundError:
        receipt = None
    if receipt is not None:
        if receipt.content_type != "application/json" or not receipt.etag:
            raise ValueError(
                "Receipt exists but cannot be validated; investigate before resolution."
            )
        data = strict_json(receipt.data)
        if validate_event(data, source_scope) not in TERMINAL or any(
            data.get(k) != v for k, v in ids.items()
        ):
            raise ValueError("Receipt identity/state mismatch; investigate before resolution.")
        if getattr(receipt, "last_modified", None) is None:
            raise ValueError("Missing trusted receipt timestamp.")
        return await apply_callback(db, data, source_scope=source_scope,
                                    receipt_written_at=receipt.last_modified)
    audit = {"operator": operator, "evidenceId": evidence_id, "source": "manual_confirmed_stop"}
    return await apply_callback(
        db,
        {
            **ids,
            "event": "failed",
            "errorCode": "EXECUTION_CONFIRMED_STOPPED",
            "errorMessage": "Generation stopped before a valid result was available.",
        },
        source_scope=source_scope,
        manual_audit=audit,
    )


async def main_async(args):
    db = database(worker=True)
    objects = storage()
    try:
        await db.check_schema()
        result = await resolve(
            db,
            objects,
            args.request_id,
            args.dispatch_id,
            args.execution_id,
            operator=args.operator,
            evidence_id=args.evidence_id,
            source_scope=args.source_scope,
        )
        print(result)
    finally:
        await objects.aclose()
        await db.dispose()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source-scope", required=True, choices=sorted(SOURCE_SCOPES))
    p.add_argument("--request-id", required=True)
    p.add_argument("--dispatch-id", required=True)
    p.add_argument("--execution-id", required=True)
    p.add_argument("--operator", required=True)
    p.add_argument("--evidence-id", required=True)
    p.add_argument("--confirmed-compute-and-writes-stopped", action="store_true", required=True)
    asyncio.run(main_async(p.parse_args()))


if __name__ == "__main__":
    main()
