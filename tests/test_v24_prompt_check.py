"""Prompt Check contract, deadline, cancellation and transaction sequencing."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException

from workshop_api import generation_service as generation
from workshop_api.generation_service import GenerationV23Service, Scope
from workshop_api.v24_prompt_check import PromptChecker, validate_verdict


def envelope(data):
    return {"code": 0, "message": "Success", "data": data}


@pytest.mark.parametrize(
    "data",
    [
        {"passed": True, "feedback": ["contradictory"]},
        {"passed": False, "feedback": []},
        {"passed": False, "feedback": ["x"] * 6},
        {"passed": False, "feedback": [" "]},
        {"passed": False, "feedback": ["x" * 513]},
        {"passed": False, "feedback": ["invalid\x00"]},
        {"passed": 1, "feedback": []},
        {"passed": True, "feedback": [], "score": 90},
        {"passed": False, "feedback": [42]},
    ],
)
def test_invalid_verdict(data):
    with pytest.raises(HTTPException) as error:
        validate_verdict(data)
    assert error.value.status_code == 503


def test_private_transport_and_credentials():
    async def scenario():
        reqid = uuid4()
        count = 0

        async def handler(request):
            nonlocal count
            count += 1
            assert str(request.url) == "https://private.invalid/api/v1/generation/prompt-check"
            assert json.loads(request.content) == {
                "requestId": str(reqid),
                "prompt": "test\u2603",
                "locale": "zh-TW",
            }
            assert not any(
                h in request.headers
                for h in (
                    "Authorization",
                    "Cookie",
                    "X-Workspace-Id",
                    "X-Expected-Workspace-Id",
                )
            )
            return httpx.Response(200, json=envelope({"passed": False, "feedback": ["Detail"]}))

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            headers={
                "Authorization": "secret",
                "Cookie": "session=x",
                "X-Workspace-Id": "internal",
                "X-Expected-Workspace-Id": "old",
            },
        ) as client:
            checker = PromptChecker("https://private.invalid", client=client)
            assert await checker.check(reqid, "test\u2603", "zh-TW") == {
                "passed": False,
                "feedback": ["Detail"],
            }
            assert count == 1

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "status,headers,raw",
    [
        (302, {"Location": "https://other.invalid/"}, b""),
        (503, {"Content-Type": "application/json"}, b"{}"),
        (200, {"Content-Type": "text/plain"}, b"{}"),
        (200, {"Content-Type": "application/json", "Content-Encoding": "gzip"}, b"{}"),
        (200, {"Content-Type": "application/json"}, b'{"code":0,"code":0}'),
        (200, {"Content-Type": "application/json"}, b'{"code":NaN}'),
        (200, {"Content-Type": "application/json"}, b"\xff"),
        (200, {"Content-Type": "application/json"}, b"x" * (64 * 1024 + 1)),
        (
            200,
            {"Content-Type": "application/json"},
            b'{"code":true,"message":"Success","data":{"passed":true,"feedback":[]}}',
        ),
    ],
)
def test_malformed_upstream_fails_closed(status, headers, raw):
    async def scenario():
        async def handler(_):
            return httpx.Response(status, content=raw, headers=headers)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(HTTPException) as error:
                await PromptChecker("https://private.invalid", client=client).check(
                    uuid4(), "ok"
                )
            assert error.value.status_code == 503

    asyncio.run(scenario())


def test_slow_drip_deadline_and_cancellation_close_stream():
    class Slow(httpx.AsyncByteStream):
        def __init__(self):
            self.closed = False
            self.started = asyncio.Event()

        async def __aiter__(self):
            self.started.set()
            for _ in range(100):
                await asyncio.sleep(0.01)
                yield b"x"

        async def aclose(self):
            self.closed = True

    async def scenario():
        stream = Slow()

        async def handler(_):
            return httpx.Response(
                200, stream=stream, headers={"Content-Type": "application/json"}
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            checker = PromptChecker(
                "https://private.invalid", client=client, deadline_seconds=0.04
            )
            with pytest.raises(HTTPException) as error:
                await checker.check(uuid4(), "ok")
            assert error.value.status_code == 504
            assert stream.closed
            stream = Slow()
            checker = PromptChecker("https://private.invalid", client=client)
            task = asyncio.create_task(checker.check(uuid4(), "ok"))
            await stream.started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert stream.closed

    asyncio.run(scenario())


def fake_service(monkeypatch, checker):
    class DB:
        def __init__(self):
            self.lock = asyncio.Lock()
            self.in_tx = set()
            self.jobs = {}

        @asynccontextmanager
        async def transaction(self):
            async with self.lock:
                task = asyncio.current_task()
                self.in_tx.add(task)
                try:
                    yield self
                finally:
                    self.in_tx.remove(task)

    db = DB()
    sc = Scope(uuid4(), "actor", "team", True, member_verified=True)
    svc = GenerationV23Service(
        db,
        SimpleNamespace(bucket="test"),
        text_enabled=True,
        text_callback_enabled=True,
        prompt_check_required=True,
        prompt_checker=checker,
    )
    checker.db = db

    async def row(c, stmt, **v):
        assert asyncio.current_task() in c.in_tx
        key = (v.get("w"), v.get("actor"), v.get("rid"))
        if "SELECT j.source_type,j.request_fingerprint" in stmt:
            return c.jobs.get(key)
        if "INSERT INTO workshop.generation_jobs" in stmt:
            assert key not in c.jobs
            c.jobs[key] = {
                "id": v["id"],
                "source_type": "text",
                "request_fingerprint": v["fingerprint"],
                "input_payload": json.loads(v["payload"]),
                "accepted_snapshot": None,
            }
            return {"id": v["id"], "created_at": None}
        raise AssertionError(stmt)

    async def check_scope(_, scope, write=False):
        assert scope == sc and write

    async def lock_source(_, source):
        assert source == "text"
        return {
            "provider_protocol": "callback_v24" if svc.text_callback_enabled else "receipt_v23",
            "admission_open": True,
        }

    async def enqueue(c, scope, jid, number, rid, fingerprint, fmt, created, name):
        item = c.jobs[(scope.workspace_id, scope.actor, rid)]
        item["fmt"] = fmt
        item["accepted_snapshot"] = generation.snapshot(jid, number, "queued")
        return item["accepted_snapshot"]

    async def refresh():
        return sc

    # The fake DB isolates Prompt Check scheduling, not the SQL name lock.
    # Real duplicate-name and concurrency checks live in test_v23_generation_pg.
    async def name_lock(c, workspace):
        assert asyncio.current_task() in c.in_tx and workspace == sc.workspace_id

    async def name_available(c, workspace, name):
        assert asyncio.current_task() in c.in_tx and workspace == sc.workspace_id
        assert name.startswith("SINGLE-")

    monkeypatch.setattr(generation, "lock_names", name_lock)
    monkeypatch.setattr(generation, "assert_name_available", name_available)
    monkeypatch.setattr(generation, "row", row)
    monkeypatch.setattr(svc, "check_scope", check_scope)
    monkeypatch.setattr(svc, "lock_source_protocol", lock_source)
    monkeypatch.setattr(svc, "enqueue_attempt", enqueue)
    return svc, db, sc, refresh


def test_gate_no_db_connection_replay_and_legacy(monkeypatch):
    async def scenario():
        class Checker:
            calls = []

            async def check(self, request_id, prompt, locale):
                assert asyncio.current_task() not in self.db.in_tx
                self.calls.append((request_id, prompt, locale))
                if prompt == "missing":
                    return {"passed": False, "feedback": ["Describe joint"]}
                return {"passed": True, "feedback": []}

        checker = Checker()
        svc, db, sc, refresh = fake_service(monkeypatch, checker)
        rejected = await svc.create_text(sc, uuid4(), "valid", "missing", reauthorize=refresh)
        assert rejected["passed"] is False and db.jobs == {}
        rid = uuid4()
        result = await svc.create_text(
            sc, rid, "valid", "  prompt\n  ", locale="zh-TW", reauthorize=refresh
        )
        item = db.jobs[(sc.workspace_id, sc.actor, rid)]
        assert item["fmt"] == "zip"
        assert item["input_payload"]["options"] == {"format": "urdf"}
        assert item["input_payload"]["prompt"] == "prompt"
        assert item["input_payload"]["promptCheck"]["policyRevision"] == "v24-urdf"
        assert checker.calls[-1] == (rid, "prompt", "zh-TW")
        svc.prompt_checker = None
        assert await svc.create_text(sc, rid, "valid", "prompt", reauthorize=refresh) == result
        assert len(checker.calls) == 2
        svc.prompt_checker = checker
        svc.text_callback_enabled = False
        with pytest.raises(HTTPException) as error:
            await svc.create_text(sc, uuid4(), "valid", "new", reauthorize=refresh)
        assert (
            error.value.status_code == 503
        )  # old receipt protocol cannot emit a new six-view job.
        assert len(checker.calls) == 2
        svc.text_callback_enabled = True
        svc.prompt_checker = None
        for options, status in [(None, 503), ({"format": "glb"}, 422)]:
            with pytest.raises(HTTPException) as error:
                await svc.create_text(
                    sc, uuid4(), "valid", "other", options, reauthorize=refresh
                )
            assert error.value.status_code == status
        with pytest.raises(HTTPException) as error:
            await svc.create_text(sc, rid, "valid", "different", reauthorize=refresh)
        assert error.value.status_code == 409
        # Existing accepted historical GLB replay retains immutable old fingerprint and receipt.
        svc.prompt_check_required = False
        legacy_rid = uuid4()
        legacy = await svc.create_text(sc, legacy_rid, "old", "legacy", {"format": "glb"})
        svc.prompt_check_required = True
        assert (
            await svc.create_text(
                sc, legacy_rid, "old", "legacy", {"format": "glb"}, reauthorize=refresh
            )
            == legacy
        )
        assert db.jobs[(sc.workspace_id, sc.actor, legacy_rid)]["fmt"] == "glb"

    asyncio.run(scenario())


def test_concurrent_quality_pass_reject_and_scope_revocation(monkeypatch):
    async def scenario():
        class Checker:
            calls = 0
            ready = asyncio.Event()
            release_pass = asyncio.Event()
            release_fail = asyncio.Event()

            async def check(self, *args):
                assert asyncio.current_task() not in self.db.in_tx
                self.calls += 1
                call = self.calls
                if call == 2:
                    self.ready.set()
                if call == 1:
                    await self.release_pass.wait()
                    return {"passed": True, "feedback": []}
                await self.release_fail.wait()
                return {"passed": False, "feedback": ["revise"]}

        checker = Checker()
        svc, db, sc, refresh = fake_service(monkeypatch, checker)
        rid = uuid4()
        first = asyncio.create_task(
            svc.create_text(sc, rid, "name", "prompt", reauthorize=refresh)
        )
        second = asyncio.create_task(
            svc.create_text(sc, rid, "name", "prompt", reauthorize=refresh)
        )
        await asyncio.wait_for(checker.ready.wait(), 1)
        checker.release_pass.set()
        winner = await first
        checker.release_fail.set()
        assert await second == winner
        assert len(db.jobs) == 1

        async def changed_scope():
            return Scope(uuid4(), sc.actor, sc.team_id, True)

        with pytest.raises(HTTPException) as error:
            await svc.create_text(sc, uuid4(), "name", "prompt", reauthorize=changed_scope)
        assert error.value.status_code == 403
        assert len(db.jobs) == 1

    asyncio.run(scenario())


def test_cancel_releases_quality_slot(monkeypatch):
    async def scenario():
        class Checker:
            started = asyncio.Event()

            async def check(self, *_):
                self.started.set()
                await asyncio.Event().wait()

        checker = Checker()
        svc, db, sc, refresh = fake_service(monkeypatch, checker)
        task = asyncio.create_task(
            svc.create_text(sc, uuid4(), "name", "prompt", reauthorize=refresh)
        )
        await checker.started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert db.jobs == {}
        for _ in range(4):
            await asyncio.wait_for(svc.prompt_check_slots.acquire(), timeout=0.05)
        assert svc.prompt_check_slots.locked()

    asyncio.run(scenario())


def test_prompt_check_default_five_minutes():
    async def scenario():
        from workshop_api.v24_prompt_check import PROMPT_CHECK_DEADLINE_SECONDS

        checker = PromptChecker("https://private.invalid")
        try:
            assert PROMPT_CHECK_DEADLINE_SECONDS == checker.deadline_seconds == 300
            assert checker.client.timeout.read == 300
            assert checker.client.timeout.connect == 5
            with pytest.raises(ValueError):
                PromptChecker("https://private.invalid", deadline_seconds=901)
        finally:
            await checker.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("raw", ["", "0", "030", "901", "1.5", "abc", "-1", " 300", "9" * 1000])
def test_prompt_check_invalid_deployment_timeout(monkeypatch, raw):
    from workshop_api.v24_prompt_check import configured_prompt_check_deadline

    monkeypatch.setenv("WORKSHOP_PROMPT_CHECK_TIMEOUT_SECONDS", raw)
    with pytest.raises(ValueError):
        configured_prompt_check_deadline()


def test_prompt_check_deployment_timeout_config(monkeypatch):
    from workshop_api.v24_prompt_check import configured_prompt_check_deadline

    monkeypatch.delenv("WORKSHOP_PROMPT_CHECK_TIMEOUT_SECONDS", raising=False)
    assert configured_prompt_check_deadline() == 300
    monkeypatch.setenv("WORKSHOP_PROMPT_CHECK_TIMEOUT_SECONDS", "420")
    assert configured_prompt_check_deadline() == 420
