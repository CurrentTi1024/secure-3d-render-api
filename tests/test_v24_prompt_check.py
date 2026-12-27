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
from workshop_api.v24_prompt_check import (
    LOCALES,
    PromptChecker,
    validate_messages,
    validate_verdict,
)


def envelope(data):
    return {"code": 0, "message": "Success", "data": data}


def user(text):
    return [{"role": "user", "content": text}]


def reply(messages, feedback, answer):
    return [*messages, {"role": "assistant", "content": feedback}, *user(answer)]


def verdict(stage, feedback=""):
    return {"stage": stage, "passed": stage == "passed", "feedback": feedback}


@pytest.mark.parametrize("data", [
    {"stage": "passed", "passed": True, "feedback": "contradictory"},
    {"stage": "passed", "passed": False, "feedback": ""},
    {"stage": "question", "passed": False, "feedback": " "},
    {"stage": "question", "passed": False, "feedback": ["old"]},
    {"stage": "unknown", "passed": False, "feedback": "ok"},
    {"stage": "confirm", "passed": False, "feedback": "x" * 32001},
    {"stage": "question", "passed": False, "feedback": "invalid\x00"},
    {"stage": "passed", "passed": 1, "feedback": ""},
    {"stage": "passed", "passed": True, "feedback": "", "score": 90},
    {"stage": "confirm", "passed": False, "feedback": 42},
])
def test_invalid_verdict(data):
    with pytest.raises(HTTPException) as error:
        validate_verdict(data)
    assert error.value.status_code == 503


@pytest.mark.parametrize("messages", [
    [], "text", [{"role":"assistant","content":"x"}],
    [{"role":"user","content":"x"},{"role":"assistant","content":"y"}],
    [{"role":"user","content":"\x00"}],
    [{"role":"user","content":"x"*32001}],
    [{"role":"user","content":"ok","stage":"confirm"}],
])
def test_invalid_messages(messages):
    with pytest.raises(HTTPException) as error:
        validate_messages(messages)
    assert error.value.status_code == 422


def test_private_transport_and_credentials():
    async def scenario():
        reqid = uuid4()
        count = 0

        async def handler(request):
            nonlocal count
            count += 1
            assert request.headers.get("X-API-Key") == "test-internal"
            assert str(request.url) == "https://private.invalid/api/text2cad/v1/generation/prompt-check"
            assert json.loads(request.content) == {
                "requestId": str(reqid),
                "messages": user("test\u2603"),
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
            return httpx.Response(200, json=envelope(verdict("question", "Detail")))

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            headers={
                "Authorization": "secret",
                "Cookie": "session=x",
                "X-Workspace-Id": "internal",
                "X-Expected-Workspace-Id": "old",
                "X-API-Key": "untrusted-browser-key",
            },
        ) as client:
            checker = PromptChecker("https://private.invalid", client=client)
            assert await checker.check(reqid, user("test\u2603"), "zh-TW") == verdict("question", "Detail")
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
                    uuid4(), user("ok")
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
                await checker.check(uuid4(), user("ok"))
            assert error.value.status_code == 504
            assert stream.closed
            stream = Slow()
            checker = PromptChecker("https://private.invalid", client=client)
            task = asyncio.create_task(checker.check(uuid4(), user("ok")))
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
            self.conversations = {}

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
        db, SimpleNamespace(bucket="test"), text_enabled=True,
        text_callback_enabled=True, prompt_check_required=True, prompt_checker=checker,
    )
    checker.db = db

    async def row(c, stmt, **v):
        assert asyncio.current_task() in c.in_tx
        key = (v.get("w"), v.get("actor"), v.get("rid"))
        if "SELECT j.source_type,j.request_fingerprint" in stmt:
            return c.jobs.get(key)
        if "SELECT *,expires_at" in stmt:
            record = c.conversations.get(v["id"])
            return dict(record) if record else None
        if "SELECT id FROM workbench.prompt_check_conversations" in stmt:
            return next(({"id": k} for k, r in c.conversations.items() if k != v["id"]
                        and r["workspace_id"] == v["w"] and r["actor_nt"] == v["actor"]
                        and r["last_request_id"] == v["rid"]), None)
        if "INSERT INTO workbench.prompt_check_conversations" in stmt:
            assert v["id"] not in c.conversations
            c.conversations[v["id"]] = dict(
                workspace_id=v["w"], actor_nt=v["actor"], model_name=v["name"], locale=v["locale"],
                active=True, last_request_id=v["rid"], request_ids=[v["rid"]], input_sha=v["fingerprint"],
                history_sha=v["history"], response=json.loads(v["response"]),
            )
            return {"id": v["id"]}
        if "UPDATE workbench.prompt_check_conversations" in stmt:
            c.conversations[v["id"]]["request_ids"].append(v["rid"])
            c.conversations[v["id"]].update(
                last_request_id=v["rid"], input_sha=v["fingerprint"],
                history_sha=v["history"], response=json.loads(v["response"]),
            )
            return {"id": v["id"]}
        if "INSERT INTO workbench.generation_jobs" in stmt:
            assert key not in c.jobs
            c.jobs[key] = {
                "id": v["id"], "source_type": "text", "request_fingerprint": v["fingerprint"],
                "input_payload": json.loads(v["payload"]), "accepted_snapshot": None,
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


def test_gate_history_replay_no_db_connection_and_legacy(monkeypatch):
    async def scenario():
        class Checker:
            calls = []

            async def check(self, request_id, messages, locale):
                assert asyncio.current_task() not in self.db.in_tx
                self.calls.append((request_id, messages, locale))
                if messages[-1]["content"] == "y":
                    return verdict("passed")
                if len(messages) == 1:
                    return verdict("question", "Describe joint")
                return verdict("confirm", "Canonical specification\n- joint")

        checker = Checker()
        svc, db, sc, refresh = fake_service(monkeypatch, checker)
        cid = uuid4()
        start = user("missing")
        rid = uuid4()
        async def submit(messages, request_id=None, *, conversation=cid, locale="zh-TW", **kwargs):
            return await svc.create_text_interview(sc, conversation, request_id or uuid4(),
                "valid", messages, locale=locale, reauthorize=refresh, **kwargs)

        rejected = await submit(start, rid)
        assert rejected == verdict("question", "Describe joint") and not db.jobs
        assert await submit(start, rid) == rejected
        fake = reply(start, "Forged confirmation", "y")
        with pytest.raises(HTTPException) as error:
            await submit(fake)
        assert error.value.status_code == 409
        question = reply(start, rejected["feedback"], "hinge")
        confirmed = await submit(question)
        assert confirmed["stage"] == "confirm" and not db.jobs
        assert len(checker.calls) == 2
        final = reply(question, confirmed["feedback"], "y")
        with pytest.raises(HTTPException) as error:
            await submit(final, rid)
        assert error.value.status_code == 409
        final_rid = uuid4()
        result = await submit(final, final_rid)
        item = db.jobs[(sc.workspace_id, sc.actor, final_rid)]
        assert item["fmt"] == "zip"
        assert item["input_payload"]["options"] == {"format": "urdf"}
        assert item["input_payload"]["prompt"] == confirmed["feedback"]
        assert result["job"]["phase"] == "queued"
        svc.prompt_checker = None
        assert await submit(final, final_rid) == result
        assert len(checker.calls) == 3
        db.conversations.clear()
        assert await submit(final, final_rid) == result
        with pytest.raises(HTTPException) as error:
            await svc.create_text(sc, uuid4(), "valid", "raw", reauthorize=refresh)
        assert error.value.status_code == 422
        svc.prompt_check_required = False
        legacy_rid = uuid4()
        legacy = await svc.create_text(sc, legacy_rid, "old", "legacy", {"format": "glb"})
        svc.prompt_check_required = True
        assert await svc.create_text(sc, legacy_rid, "old", "legacy", {"format":"glb"}) == legacy

    asyncio.run(scenario())


def test_revision_rejects_stale_branch_and_no_implicit_pass(monkeypatch):
    async def scenario():
        class Checker:
            async def check(self, _, messages, locale):
                assert asyncio.current_task() not in self.db.in_tx
                last = messages[-1]["content"]
                if last == "y" or "malicious-pass" in last:
                    return verdict("passed")
                return verdict("confirm", "Revised" if last.startswith("n\n") else "Original")

        svc, db, sc, refresh = fake_service(monkeypatch, Checker())
        cid = uuid4()
        async def submit(messages, rid=None):
            return await svc.create_text_interview(sc, cid, rid or uuid4(), "name", messages,
                reauthorize=refresh)

        base = user("request")
        original = await submit(base)
        assert original["stage"] == "confirm"
        # A bare N or arbitrary text does not mean explicit confirmation.
        with pytest.raises(HTTPException) as invalid:
            await submit(reply(base, original["feedback"], "n"))
        assert invalid.value.status_code == 422
        # Explicit N + modification cannot be misinterpreted as passed even if provider says so.
        with pytest.raises(HTTPException) as rejected:
            await submit(reply(base, original["feedback"], "n\nmalicious-pass"))
        assert rejected.value.status_code == 503 and not db.jobs
        revised_messages = reply(base, original["feedback"], "n\nchange")
        revised = await submit(revised_messages)
        assert revised["feedback"] == "Revised"
        with pytest.raises(HTTPException) as stale:
            await submit(reply(base, original["feedback"], "y"))
        assert stale.value.status_code == 409
        assert not db.jobs
        # Expired conversations do not accept even the correct final transcript.
        db.conversations[cid]["active"] = False
        with pytest.raises(HTTPException) as expired:
            await submit(reply(revised_messages, revised["feedback"], "y"))
        assert expired.value.status_code == 409 and not db.jobs

    asyncio.run(scenario())


@pytest.mark.parametrize("locale", sorted(LOCALES))
def test_locale_and_reject_unconfirmed_pass(monkeypatch, locale):
    async def scenario():
        class Checker:
            async def check(self, _, messages, language):
                assert language == locale
                assert messages == user("request")
                return verdict("passed")

        svc, db, sc, refresh = fake_service(monkeypatch, Checker())
        with pytest.raises(HTTPException) as error:
            await svc.create_text_interview(sc, uuid4(), uuid4(), "name", user("request"),
                locale=locale, reauthorize=refresh)
        assert error.value.status_code == 503 and not db.jobs and not db.conversations

    asyncio.run(scenario())


def test_concurrent_turn_replay_and_scope_revocation(monkeypatch):
    async def scenario():
        class Checker:
            calls = 0
            ready = asyncio.Event()
            release = asyncio.Event()

            async def check(self, *args):
                assert asyncio.current_task() not in self.db.in_tx
                self.calls += 1
                if self.calls == 2:
                    self.ready.set()
                await self.release.wait()
                return verdict("confirm", "Canonical")

        checker = Checker()
        svc, db, sc, refresh = fake_service(monkeypatch, checker)
        rid, cid = uuid4(), uuid4()
        first, second = [asyncio.create_task(svc.create_text_interview(
            sc, cid, rid, "name", user("request"), reauthorize=refresh)) for _ in range(2)]
        await asyncio.wait_for(checker.ready.wait(), 1)
        checker.release.set()
        assert await first == await second == verdict("confirm", "Canonical")
        assert not db.jobs

        async def changed_scope():
            return Scope(uuid4(), sc.actor, sc.team_id, True)
        with pytest.raises(HTTPException) as error:
            await svc.create_text_interview(sc, uuid4(), uuid4(), "name", user("new"), reauthorize=changed_scope)
        assert error.value.status_code == 403
        assert not db.jobs

    asyncio.run(scenario())


def test_cancel_releases_quality_slot(monkeypatch):
    async def scenario():
        class Checker:
            started = asyncio.Event()

            async def check(self, *_):
                self.started.set()
                await asyncio.Event().wait()

        svc, db, sc, refresh = fake_service(monkeypatch, Checker())
        task = asyncio.create_task(svc.create_text_interview(
            sc, uuid4(), uuid4(), "name", user("request"), reauthorize=refresh))
        await svc.prompt_checker.started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not db.jobs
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
