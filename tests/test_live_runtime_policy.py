"""Runtime config snapshots; use real disposable PostgreSQL in CI."""
import asyncio
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import psycopg
import pytest
from fastapi import HTTPException
from workbench_fixtures import alembic
from workbench_fixtures import dsn as dsn

from workshop_api.db import WorkbenchDatabase
from workshop_api.generation_input import digest
from workshop_api.generation_service import GenerationService, Scope, row, run
from workshop_api.image_cad_timeout import as_time, attempt_timing, delivery_timing
from workshop_api.runtime_policy import (
    feature_enabled,
    read_editor_timeout,
    read_generation_timeouts,
    read_interactive_retry_base,
    read_prompt_check_timeout,
)
from workshop_api.v24_callback import apply_callback, public_error_message, validate_event
from workshop_api.v24_generation_worker import GenerationV24Worker


def test_attempt_snapshot_ignores_later_policy(monkeypatch):
    now = datetime.now(timezone.utc)
    old = {"image_generation_timeout_seconds": 720, "delivery_timeout_seconds": 33,
           "reconcile_grace_seconds": 12}
    record = {"callback_receipt": {}, "claimed_at": now}
    timing = attempt_timing(record, "image_video", policy=old)
    assert (as_time(timing["generationDeadlineAt"]) - now).total_seconds() == 720
    assert timing["deliverySeconds"] == 33 and timing["graceSeconds"] == 12
    record["callback_receipt"]["timing"] = timing
    monkeypatch.setenv("IMAGE_CAD_GENERATION_TIMEOUT_SECONDS", "invalid")
    updated = attempt_timing(record, "image_video", policy={
        **old, "image_generation_timeout_seconds": 3600, "delivery_timeout_seconds": 99,
    })
    assert updated == timing
    delivery = delivery_timing(updated, now)
    assert (as_time(delivery["deadlineAt"])-now).total_seconds() == 33
    assert delivery["generationDeadlineAt"] == timing["generationDeadlineAt"]


def test_long_multiline_terminal_diagnostic():
    data = dict(requestId=str(uuid4()), dispatchId=str(uuid4()), executionId=str(uuid4()),
                event="failed", errorCode="GENERATION_FAILED", errorMessage="A"*1500+"\nStack trace")
    assert validate_event(data) == "failed"
    assert public_error_message(data["errorMessage"]) == "A"*512
    assert public_error_message("\n\t") == "Generation failed. Please retry or contact support."
    assert public_error_message("One.\nTwo.") == "One."
    for unsafe in ("bad\x00", "bad\ud800"):
        with pytest.raises(HTTPException):
            validate_event({**data, "errorMessage": unsafe})


def test_runtime_migration_preserves_dba_config_and_seeds_legacy_values(dsn, monkeypatch):
    monkeypatch.setenv("IMAGE_CAD_GENERATION_TIMEOUT_SECONDS", "735")
    monkeypatch.setenv("WORKSHOP_SURFACE_EDIT", "0")
    alembic(dsn, "upgrade", "0019_dispatch_backoff")
    with psycopg.connect(dsn) as conn:
        conn.execute("""INSERT INTO workbench.common_configs (id,config_group,config_key,config_value,updated_by)
            VALUES(gen_random_uuid(),'job_policy','text_generation_timeout_seconds','1111','dba')""")
    alembic(dsn, "upgrade", "head")

    async def scenario():
        db = WorkbenchDatabase(dsn, allow_local_plaintext=True)
        try:
            async with db.transaction() as tx:
                assert (await read_generation_timeouts(tx,"text"))["text_generation_timeout_seconds"] == 1111
                assert (await read_generation_timeouts(tx,"image_video"))["image_generation_timeout_seconds"] == 735
                assert not await feature_enabled(tx, "surface_edit_enabled", True)
                assert await read_editor_timeout(tx,foreground=True) == 90
                assert await read_prompt_check_timeout(tx) == 300
                assert await read_interactive_retry_base(tx) == 10
                await run(tx,"UPDATE workbench.common_configs SET config_value='true' WHERE config_key='surface_edit_enabled'")
                await run(tx,"UPDATE workbench.common_configs SET config_value='42.5' WHERE config_key='editor_save_timeout_seconds'")
                await run(tx,"UPDATE workbench.common_configs SET config_value='200' WHERE config_key='prompt_check_timeout_seconds'")
                await run(tx,"UPDATE workbench.common_configs SET config_value='25' WHERE config_key='interactive_retry_base_seconds'")
            async with db.transaction() as tx:
                assert await feature_enabled(tx, "surface_edit_enabled", True)
                assert not await feature_enabled(tx, "surface_edit_enabled", False)
                assert await read_editor_timeout(tx,foreground=True) == 42.5
                assert await read_prompt_check_timeout(tx) == 200
                assert await read_interactive_retry_base(tx) == 25
        finally:
            await db.dispose()
    asyncio.run(scenario())


def test_real_claim_and_replay_use_live_pg_policy_on_new_attempt_only(dsn):
    alembic(dsn,"upgrade","head")

    async def scenario():
        db = WorkbenchDatabase(dsn,allow_local_plaintext=True)
        actor, team = "runtime_nt", "runtime_team"
        scope = Scope(actor, team, True, member_verified=True)
        service = GenerationService(db, type("Store",(),{"bucket":"workbench-test"})(),
            text_enabled=True,text_callback_enabled=True)
        worker_a = GenerationV24Worker(service,object(),scope="text")
        worker_b = GenerationV24Worker(service,object(),scope="text")

        async def create(name):
            result = await service.create_text(scope,uuid4(),name,"Test prompt",{"format":"urdf"})
            return UUID(result["jobId"])

        async def dispatch(worker, jid):
            claim = await worker.claim()
            assert claim and claim.values["job_id"] == jid
            payload = worker.payload(claim)
            assert await worker.mark_sent(claim,payload)
            ids = {"requestId":payload["requestId"],"dispatchId":payload["dispatchId"],"executionId":str(uuid4())}
            event = {**ids,"event":"claim","requestSha256":digest({k:v for k,v in payload.items() if k!="dispatchId"})}
            return claim,event,ids

        async def read_attempt(claim):
            async with db.transaction() as tx:
                return await row(tx,"SELECT * FROM workbench.job_execute_log WHERE id=:id",id=claim.id)

        try:
            async with db.transaction() as tx:
                await run(tx,"""INSERT INTO workbench.team_workspaces(team_id,team_name,members,updated_by)
                    VALUES(:team,:team,'[{"nt":"runtime_nt","username":"Test"}]'::jsonb,:actor)""",
                    team=team,actor=actor)
                await run(tx,"UPDATE workbench.job_runtime_config SET max_active=4,admission_open=true")
            first_job = await create("First")
            claim, event, ids = await dispatch(worker_a,first_job)
            ack = await apply_callback(db,event,source_scope="text")
            before = await read_attempt(claim)
            assert (before["due_at"]-before["claimed_at"]).total_seconds() == 1800
            async with db.transaction() as tx:
                await run(tx,"UPDATE workbench.job_runtime_config SET generation_timeout_seconds=0 WHERE scope='text'")
                # Bad text config doesn't stop image scope.
                assert (await read_generation_timeouts(tx,"image_video"))["image_generation_timeout_seconds"] == 600
            second_job = await create("Second")
            assert await worker_b.claim() is None
            assert (await service.detail(scope, second_job))["paused"] is True
            assert await apply_callback(db,event,source_scope="text") == ack
            assert (await read_attempt(claim))["callback_receipt"]["timing"] == before["callback_receipt"]["timing"]
            failure = {**ids,"event":"failed","errorCode":"GENERATION_FAILED","errorMessage":"x"*900+"\nProvider stack"}
            failed_ack = await apply_callback(db,failure,source_scope="text")
            assert await apply_callback(db,failure,source_scope="text") == failed_ack
            failed = await read_attempt(claim)
            assert failed["state"] == "failed" and failed["released_at"] and failed["due_at"] is None
            assert failed["error_message"] == "x"*512
            assert failed["callback_receipt"]["failed"]["payload"]["errorMessage"] == failure["errorMessage"]
            async with db.transaction() as tx:
                await run(tx,"UPDATE workbench.job_runtime_config SET generation_timeout_seconds=1234 WHERE scope='text'")
                await run(tx,"UPDATE workbench.job_runtime_config SET delivery_timeout_seconds=75 WHERE scope='global'")
                await run(tx,"UPDATE workbench.job_runtime_config SET reconcile_grace_seconds=13 WHERE scope='global'")
            second, second_claim, _ = await dispatch(worker_b,second_job)
            await apply_callback(db,second_claim,source_scope="text")
            next_record = await read_attempt(second)
            assert (next_record["due_at"]-next_record["claimed_at"]).total_seconds()==1234
            assert next_record["callback_receipt"]["timing"]["deliverySeconds"]==75
            assert next_record["callback_receipt"]["timing"]["graceSeconds"]==13
            body = worker_b.payload(second)
            allocated = body["output"]
            output_files = [{"key": allocated["modelKey"], "bytes": 1, "sha256":"f"*64,
                "contentType": "application/zip"}]
            output_files += [{"key": key,"bytes":1,"sha256":"f"*64,"contentType":"image/png"}
                for key in allocated["views"].values()]
            terminal = {k: second_claim[k] for k in ("requestId","dispatchId","executionId")}
            terminal.update(event="succeeded",files=output_files)
            await apply_callback(db,terminal,source_scope="text")
            verifying = await worker_a.claim()
            assert verifying.id == second.id and verifying.values["state"] == "verifying"
            verify_end = as_time(verifying.values["callback_receipt"]["timing"]["verifyDeadlineAt"])
            # Simulate transient object retrieval failure. No re-dispatch and no
            # extension of the immutable verify deadline; a real retry can fit.
            await worker_a.defer_or_revoke(verifying)
            deferred = await read_attempt(second)
            assert deferred["state"] == "verifying" and deferred["due_at"] < verify_end
            assert deferred["callback_receipt"]["timing"]["verifyDeadlineAt"] == verifying.values["callback_receipt"]["timing"]["verifyDeadlineAt"]
            assert deferred["execution_id"] == next_record["execution_id"]
        finally:
            await db.dispose()
    asyncio.run(scenario())


def test_live_policy_read_fails_only_the_affected_scope():
    class Result:
        def __init__(self, records):
            self.records = records

        def mappings(self):
            return self

        def all(self):
            return self.records

    class DB:
        def __init__(self):
            self.data = {
                "image_generation_timeout_seconds": 0,
                "text_generation_timeout_seconds": 777,
                "delivery_timeout_seconds": 75,
                "reconcile_grace_seconds": 15,
                "prompt_check_timeout_seconds": 400,
            }

        async def execute(self, sql, args):
            if "job_runtime_config" in str(sql):
                scope = args["scope"]
                key = "image_generation_timeout_seconds" if scope == "image_video" else "text_generation_timeout_seconds"
                return Result([{"scope": "global", **{k:self.data[k] for k in ("delivery_timeout_seconds","reconcile_grace_seconds")}},
                               {"scope": scope, "generation_timeout_seconds":self.data[key]}])
            assert "config_key=ANY" in str(sql)
            return Result([{"config_key": key, "config_value": self.data[key]} for key in args["keys"] if key in self.data])

    async def scenario():
        conn = DB()
        assert (await read_generation_timeouts(conn, "text"))["text_generation_timeout_seconds"] == 777
        with pytest.raises(HTTPException) as invalid:
            await read_generation_timeouts(conn, "image_video")
        assert invalid.value.status_code == 503
        conn.data["image_generation_timeout_seconds"] = 800
        assert (await read_generation_timeouts(conn, "image_video"))["image_generation_timeout_seconds"] == 800
        conn.data["delivery_timeout_seconds"] = True
        for scope in ("image_video","text"):
            with pytest.raises(HTTPException):
                await read_generation_timeouts(conn, scope)
        assert await read_prompt_check_timeout(conn) == 400
        assert await read_interactive_retry_base(conn) is None
        conn.data["interactive_retry_base_seconds"] = 30
        assert await read_interactive_retry_base(conn) == 30

    asyncio.run(scenario())


def test_formal_runtime_consolidation_preserves_existing_dba_scope_values(dsn):
    alembic(dsn, "upgrade", "0021_media_file_types")
    with psycopg.connect(dsn) as c:
        c.execute("UPDATE workbench.common_configs SET config_value='5'::jsonb WHERE config_key='image_video_max_dispatch_retries'")
        c.execute("UPDATE workbench.common_configs SET config_value='43'::jsonb WHERE config_key='text_dispatch_retry_base_seconds'")
        c.execute("UPDATE workbench.common_configs SET config_value='99'::jsonb WHERE config_key='busy_cooldown_seconds'")
        c.execute("UPDATE workbench.common_configs SET is_active=false WHERE config_key='image_generation_timeout_seconds'")
        c.execute("UPDATE workbench.common_configs SET config_value='777'::jsonb WHERE config_key='prompt_check_timeout_seconds'")
        c.execute("UPDATE workbench.job_runtime_config SET max_active=7,updated_by='dba' WHERE scope='global'")
    alembic(dsn, "upgrade", "head")
    with psycopg.connect(dsn) as c:
        assert c.execute("SELECT max_active,busy_cooldown_seconds,updated_by FROM workbench.job_runtime_config WHERE scope='global'").fetchone() == (7,99,"dba")
        assert c.execute("SELECT max_dispatch_retries,generation_timeout_seconds FROM workbench.job_runtime_config WHERE scope='image_video'").fetchone() == (5,None)
        assert c.execute("SELECT dispatch_retry_base_seconds FROM workbench.job_runtime_config WHERE scope='text'").fetchone() == (43,)
        assert c.execute("SELECT count(*) FROM workbench.common_configs WHERE config_group='job_policy'").fetchone() == (0,)
        assert c.execute("SELECT config_group,config_value FROM workbench.common_configs WHERE config_key='prompt_check_timeout_seconds'").fetchone() == ("workbench_policy",777)



def test_runtime_migration_missing_destination_rolls_back(dsn):
    alembic(dsn, "upgrade", "0022_vendor_links")
    with psycopg.connect(dsn) as conn:
        conn.execute("""UPDATE workbench.common_configs SET config_value='1111'
            WHERE config_group='job_policy' AND config_key='text_generation_timeout_seconds'""")
        conn.execute("DELETE FROM workbench.job_runtime_config WHERE scope='text'")
    failed = alembic(dsn, "upgrade", "head", ok=False)
    assert failed.returncode != 0 and "exactly global, image_video and text" in failed.stderr
    with psycopg.connect(dsn) as conn:
        assert conn.execute("""SELECT config_value FROM workbench.common_configs
            WHERE config_group='job_policy' AND config_key='text_generation_timeout_seconds'""").fetchone()[0] == 1111
        assert conn.execute("""SELECT count(*) FROM information_schema.columns WHERE table_schema='workbench'
            AND table_name='job_runtime_config' AND column_name='generation_timeout_seconds'""").fetchone()[0] == 0
        conn.execute("""INSERT INTO workbench.job_runtime_config
            (scope,max_active,worker_max_active,admission_open,updated_by) VALUES ('text',2,NULL,true,'dba')""")
    alembic(dsn, "upgrade", "head")
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT generation_timeout_seconds FROM workbench.job_runtime_config WHERE scope='text'").fetchone()[0] == 1111



def test_missing_maintenance_policy_never_falls_back_to_physical_gc(dsn, caplog):
    from workshop_api.platform.garbage import _config, collect_asset_garbage
    alembic(dsn, "upgrade", "head")
    async def scenario():
        db = WorkbenchDatabase(dsn, allow_local_plaintext=True)
        try:
            assert (await _config(db))[2:] == (24,24,30,90)
            async with db.transaction() as tx:
                await run(tx,"UPDATE workbench.common_configs SET config_value='720' WHERE config_group='maintenance' AND config_key='job_input_retry_hours'")
            assert (await _config(db))[3] == 720
            for update in ("UPDATE workbench.common_configs SET is_active=false", "UPDATE workbench.common_configs SET is_active=true, config_value='\"invalid\"'::jsonb"):
                async with db.transaction() as tx:
                    await run(tx,update+" WHERE config_group='maintenance' AND config_key='job_input_retry_hours'")
                with pytest.raises(ValueError, match="job_input_retry_hours"):
                    await _config(db)
                assert await collect_asset_garbage(db,object()) == 0
            assert "workbench_gc_run_failed" in caplog.text
        finally:
            await db.dispose()
    asyncio.run(scenario())

def test_final_receipt_after_worker_outage_uses_trusted_write_time_and_fence(dsn):
    from workshop_api.image_cad_timeout import close_at
    alembic(dsn, "upgrade", "head")
    async def scenario():
        db = WorkbenchDatabase(dsn, allow_local_plaintext=True)
        scope = Scope("tester", "TEAM", True, member_verified=True)
        svc = GenerationService(db, type("Store", (), {"bucket":"workbench-test"})(),
                                text_enabled=True, text_callback_enabled=True)
        worker = GenerationV24Worker(svc, object(), scope="text")
        try:
            async with db.transaction() as tx:
                await run(tx,"""INSERT INTO workbench.team_workspaces(team_id,team_name,members,updated_by)
                    VALUES('TEAM','TEAM','[{"nt":"tester","username":"Test"}]'::jsonb,'tester')""")
            async def begin(label):
                job = await svc.create_text(scope,uuid4(),label,"test model",{"format":"urdf"})
                claim = await worker.claim()
                assert str(claim.values["job_id"]) == job["jobId"]
                body = worker.payload(claim)
                assert await worker.mark_sent(claim,body)
                ids = dict(requestId=body["requestId"],dispatchId=body["dispatchId"],executionId=str(uuid4()))
                start = {**ids, "event":"claim","requestSha256":digest({k:v for k,v in body.items() if k!="dispatchId"})}
                assert (await apply_callback(db,start,source_scope="text"))["granted"]
                async with db.transaction() as tx:
                    await run(tx,"""UPDATE workbench.job_execute_log SET due_at=clock_timestamp(),
                        callback_receipt=jsonb_set(callback_receipt,'{timing,deadlineAt}',to_jsonb(clock_timestamp()-interval '61 seconds')) WHERE id=:id""",id=claim.id)
                recovery = await worker.claim()
                assert recovery.id == claim.id
                cutoff=close_at(recovery.values["callback_receipt"]["timing"])
                terminal={**ids,"event":"failed","errorCode":"GENERATION_FAILED","errorMessage":"Provider stopped."}
                return recovery,cutoff,terminal,start
            claim,cutoff,event,start=await begin("early receipt")
            for value in (event,start):
                with pytest.raises(HTTPException) as exc:
                    await apply_callback(db,value,source_scope="text")
                assert exc.value.status_code==409
            with pytest.raises(HTTPException) as exc:
                await apply_callback(db,event,source_scope="text",receipt_written_at=cutoff-timedelta(seconds=1),worker_fence=uuid4())
            assert exc.value.status_code==409
            good=await apply_callback(db,event,source_scope="text",receipt_written_at=cutoff-timedelta(seconds=1),worker_fence=claim.fence)
            assert good["applied"]
            assert await apply_callback(db,event,source_scope="text")==good
            late,cutoff,event,_=await begin("late receipt")
            with pytest.raises(HTTPException) as exc:
                await apply_callback(db,event,source_scope="text",receipt_written_at=cutoff+timedelta(seconds=1),worker_fence=late.fence)
            assert exc.value.status_code==409
            await worker.defer_or_revoke(late)
            async with db.transaction() as tx:
                record=await row(tx,"SELECT state,callback_receipt FROM workbench.job_execute_log WHERE id=:id",id=late.id)
                assert record["state"]=="failed" and record["callback_receipt"]["platformTimeout"]
        finally:
            await db.dispose()
    asyncio.run(scenario())
