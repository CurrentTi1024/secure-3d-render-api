"""Explicit task removal preserves durable identity and physical saved files."""
import asyncio
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from test_generation_schema122_pg import MemoryStore
from workbench_fixtures import alembic
from workbench_fixtures import dsn as dsn

from workshop_api.db import WorkbenchDatabase
from workshop_api.generation_service import (
    GenerationService,
    Scope,
    row,
    run,
    schedule_generation_gc,
)
from workshop_api.v24_generation_worker import GenerationV24Worker


def test_queue_cancel_remove_and_dedupe(dsn):
    alembic(dsn,"upgrade","head")
    async def scenario():
        db=WorkbenchDatabase(dsn,allow_local_plaintext=True)
        scope=Scope("test_nt","delete_test",True,member_verified=True)
        svc=GenerationService(db,MemoryStore(),text_enabled=True,text_callback_enabled=True)
        try:
            async with db.transaction() as c:
                await run(c,"""INSERT INTO workbench.team_workspaces(team_id,team_name,members,updated_by)
                    VALUES('delete_test','Delete test','[{"nt":"test_nt","username":"Test"}]'::jsonb,'test')""")
            rid=uuid4()
            job=await svc.create_text(scope,rid,"Test","Test prompt")
            jid=UUID(job["jobId"])
            detail=await svc.detail(scope,jid)
            assert detail["canCancel"] and not detail["canDelete"]
            with pytest.raises(HTTPException) as active:
                await svc.remove_task(scope,jid,1,"failed")
            assert active.value.status_code==409
            with pytest.raises(HTTPException) as stale:
                await svc.remove_task(scope,jid,2,"queued",cancel=True)
            assert stale.value.status_code==409
            result=await svc.remove_task(scope,jid,1,"queued",cancel=True)
            assert result["cancelled"]
            assert await svc.remove_task(scope,jid,1,"queued",cancel=True)==result
            detail=await svc.detail(scope,jid)
            assert detail["phase"]=="failed" and detail["errorCode"]=="QUEUE_CANCELLED"
            assert detail["canDelete"] and not detail["canRetry"] and not detail["canCancel"]
            assert await GenerationV24Worker(svc,object(),scope="text").claim() is None
            result=await svc.remove_task(scope,jid,1,"failed")
            assert result["deleted"]
            assert await svc.remove_task(scope,jid,1,"failed")==result
            with pytest.raises(HTTPException) as hidden:
                await svc.detail(scope,jid)
            assert hidden.value.status_code==404
            assert (await svc.list_jobs(scope,1,10,None,None,None))["total"]==0
            with pytest.raises(HTTPException) as replay:
                await svc.create_text(scope,rid,"Test","Test prompt")
            assert replay.value.status_code==410
            async with db.transaction() as c:
                removed=await row(c,"SELECT * FROM workbench.generation_jobs WHERE id=:id",id=jid)
                assert removed["is_deleted"] and removed["input_state"]=="deleted" and removed["input_payload"]=={}
                attempt=await row(c,"SELECT * FROM workbench.job_execute_log WHERE job_id=:id",id=jid)
                assert attempt["state"]=="failed" and attempt["execution_id"] is None and attempt["released_at"] is None
            await schedule_generation_gc(db,retry_hours=24,receipt_days=30,discarded_days=90)
        finally:
            await db.dispose()
    asyncio.run(scenario())


@pytest.mark.parametrize("save",[False,True])
def test_terminal_remove_retains_saved_and_schedules_only_unsaved(dsn,save):
    import hashlib
    import io

    from test_generation_schema122_pg import glb, png

    from workshop_api.generation_input import digest
    from workshop_api.platform.file_ops import manifest_keys
    from workshop_api.v24_callback import apply_callback

    alembic(dsn,"upgrade","head")
    async def scenario():
        db=WorkbenchDatabase(dsn,allow_local_plaintext=True)
        scope=Scope("test_nt","delete_test",True,member_verified=True)
        store=MemoryStore()
        svc=GenerationService(db,store,text_enabled=True,text_callback_enabled=True)
        worker=GenerationV24Worker(svc,object(),scope="text")
        try:
            async with db.transaction() as c:
                await run(c,"""INSERT INTO workbench.team_workspaces(team_id,team_name,members,updated_by)
                    VALUES('delete_test','Delete test','[{"nt":"test_nt","username":"Test"}]'::jsonb,'test')""")
            job=await svc.create_text(scope,uuid4(),"Test","Test prompt",{"format":"glb"})
            jid=UUID(job["jobId"])
            claim=await worker.claim()
            payload=worker.payload(claim)
            assert await worker.mark_sent(claim,payload)
            ids={"requestId":payload["requestId"],"dispatchId":payload["dispatchId"],"executionId":str(uuid4())}
            assert (await apply_callback(db,{**ids,"event":"claim","requestSha256":digest({k:v for k,v in payload.items() if k!="dispatchId"})},source_scope="text"))["granted"]
            detail=await svc.detail(scope,jid)
            assert not detail["canCancel"] and not detail["canDelete"]
            with pytest.raises(HTTPException) as active:
                await svc.remove_task(scope,jid,1,"queued",cancel=True)
            assert active.value.status_code==409
            files=[]
            for key,mime,value in [(payload["output"]["modelKey"],"model/gltf-binary",glb())]+[
                (key,"image/png",png((512,360),"RGB")) for key in payload["output"]["views"].values()]:
                sha=hashlib.sha256(value).hexdigest()
                await store.put_file(store.bucket,key,io.BytesIO(value),mime,sha,len(value))
                files.append({"key":key,"bytes":len(value),"sha256":sha,"contentType":mime})
            terminal={**ids,"event":"succeeded","files":files}
            await apply_callback(db,terminal,source_scope="text")
            assert await worker.tick()
            assert (await svc.detail(scope,jid))["canDelete"]
            if save:
                await svc.decide(scope,jid,1,uuid4(),"save")
            async with db.transaction() as c:
                asset=await row(c,"SELECT * FROM workbench.assets WHERE attempt_id=:id",id=claim.id)
                original_keys=manifest_keys(asset["file_manifest"])
                assert original_keys
            if save:
                with pytest.raises(HTTPException) as stale_phase:
                    await svc.remove_task(scope,jid,1,"pending_review")
                assert stale_phase.value.status_code==409
            assert (await svc.remove_task(scope,jid,1,"saved" if save else "pending_review"))["deleted"]
            await schedule_generation_gc(db,retry_hours=24,receipt_days=30,discarded_days=90)
            async with db.transaction() as c:
                asset=await row(c,"SELECT * FROM workbench.assets WHERE attempt_id=:id",id=claim.id)
                op=await row(c,"SELECT * FROM workbench.file_ops WHERE target_type='job_output' AND target_id=:id",id=claim.id)
                if save:
                    assert asset["state"]=="saved" and asset["is_deleted"] and manifest_keys(asset["file_manifest"])==original_keys
                    assert op is None
                else:
                    assert asset["state"]=="discarded" and asset["file_manifest"] is None
                    assert op and set(op["cleanup_keys"])==original_keys
            # Idempotent terminal event is not a new publication.
            await apply_callback(db,terminal,source_scope="text")
            with pytest.raises(HTTPException) as hidden:
                await svc.detail(scope,jid)
            assert hidden.value.status_code==404
        finally:
            await db.dispose()
    asyncio.run(scenario())
