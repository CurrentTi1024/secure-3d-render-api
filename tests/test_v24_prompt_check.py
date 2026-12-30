"""Prompt Check contract, deadline, cancellation and transaction sequencing."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException

from workshop_api.generation_service import GenerationService, Scope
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


@pytest.mark.parametrize(
    "data",
    [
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
    ],
)
def test_invalid_verdict(data):
    with pytest.raises(HTTPException) as error:
        validate_verdict(data)
    assert error.value.status_code == 503


@pytest.mark.parametrize(
    "messages",
    [
        [],
        "text",
        [{"role": "assistant", "content": "x"}],
        [{"role": "user", "content": "x"}, {"role": "assistant", "content": "y"}],
        [{"role": "user", "content": "\x00"}],
        [{"role": "user", "content": "x" * 32001}],
        [{"role": "user", "content": "ok", "stage": "confirm"}],
    ],
)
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
            assert (
                str(request.url)
                == "https://private.invalid/api/text2cad/v1/generation/prompt-check"
            )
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
            assert await checker.check(reqid, user("test\u2603"), "zh-TW") == verdict(
                "question", "Detail"
            )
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
            self.in_tx = set()

        @asynccontextmanager
        async def transaction(self):
            task = asyncio.current_task()
            self.in_tx.add(task)
            try:
                yield self
            finally:
                self.in_tx.remove(task)

    db = DB()
    sc = Scope("actor", "team", True, member_verified=True)
    svc = GenerationService(
        db,
        SimpleNamespace(bucket="test"),
        text_enabled=True,
        text_callback_enabled=True,
        prompt_checker=checker,
    )
    checker.db = db

    async def check_scope(_, scope, write=False):
        assert asyncio.current_task() in db.in_tx and scope == sc and write

    async def refresh():
        return sc

    monkeypatch.setattr(svc, "check_scope", check_scope)

    async def read_timeout(_):
        assert asyncio.current_task() in db.in_tx
        return 300

    monkeypatch.setattr("workshop_api.generation_service.read_prompt_check_timeout", read_timeout)
    return svc, db, sc, refresh


def test_stateless_gate_no_db_connection_no_job(monkeypatch):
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

        async def submit(messages, request_id=None, *, locale="zh-TW"):
            return await svc.create_text_interview(
                sc,
                cid,
                request_id or uuid4(),
                "valid",
                messages,
                locale=locale,
                reauthorize=refresh,
            )

        assert await submit(start, rid) == verdict("question", "Describe joint")
        # Browser owns conversation and replay, no persisted interview rows or jobs.
        assert await submit(start, rid) == verdict("question", "Describe joint")
        revised = reply(start, "Describe joint", "revolute")
        feedback = "Canonical specification\n- joint"
        assert await submit(revised) == verdict("confirm", feedback)
        assert await submit(reply(revised, feedback, "y")) == verdict("passed")
        assert len(checker.calls) == 4 and not db.in_tx

    asyncio.run(scenario())


@pytest.mark.parametrize("locale", sorted(LOCALES))
def test_locale_and_stateless_pass(monkeypatch, locale):
    async def scenario():
        class Checker:
            async def check(self, _, messages, language):
                assert language == locale
                assert messages == user("request")
                return verdict("passed")

        svc, db, sc, refresh = fake_service(monkeypatch, Checker())
        assert await svc.create_text_interview(
            sc, uuid4(), uuid4(), "name", user("request"), locale=locale, reauthorize=refresh
        ) == verdict("passed")
        assert not db.in_tx

    asyncio.run(scenario())


def test_concurrent_turn_and_scope_revocation(monkeypatch):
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
        first, second = [
            asyncio.create_task(
                svc.create_text_interview(
                    sc, cid, rid, "name", user("request"), reauthorize=refresh
                )
            )
            for _ in range(2)
        ]
        await asyncio.wait_for(checker.ready.wait(), 1)
        checker.release.set()
        assert await first == await second == verdict("confirm", "Canonical")
        assert not db.in_tx

        async def changed_scope():
            return Scope(sc.actor, "another-team", True)

        with pytest.raises(HTTPException) as error:
            await svc.create_text_interview(
                sc, uuid4(), uuid4(), "name", user("new"), reauthorize=changed_scope
            )
        assert error.value.status_code == 403

    asyncio.run(scenario())


def test_cancel_releases_quality_slot(monkeypatch):
    async def scenario():
        class Checker:
            started = asyncio.Event()

            async def check(self, *_):
                self.started.set()
                await asyncio.Event().wait()

        svc, db, sc, refresh = fake_service(monkeypatch, Checker())
        task = asyncio.create_task(
            svc.create_text_interview(
                sc, uuid4(), uuid4(), "name", user("request"), reauthorize=refresh
            )
        )
        await svc.prompt_checker.started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not db.in_tx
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


def test_live_request_deadline_snapshot(monkeypatch):
    async def scenario():
        class Checker:
            calls = 0
            async def check(self, request_id, messages, locale):
                assert asyncio.current_task() not in self.db.in_tx
                self.calls += 1
                if self.calls == 1:
                    await asyncio.sleep(2)
                return verdict("question", "detail")
        checker = Checker()
        svc, db, scope, refresh = fake_service(monkeypatch, checker)
        budget = 1

        async def live_budget(_):
            assert asyncio.current_task() in db.in_tx
            return budget

        monkeypatch.setattr("workshop_api.generation_service.read_prompt_check_timeout", live_budget)
        with pytest.raises(HTTPException) as timed_out:
            await svc.create_text_interview(scope, uuid4(), uuid4(), "Name", user("test"), reauthorize=refresh)
        assert timed_out.value.status_code == 504
        budget = 2
        answer = await svc.create_text_interview(scope, uuid4(), uuid4(), "Name", user("test"), reauthorize=refresh)
        assert answer == verdict("question", "detail")
        assert checker.calls == 2
    asyncio.run(scenario())
