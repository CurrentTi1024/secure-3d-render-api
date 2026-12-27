"""Worker probes read bounded atomic markers without consuming a PG connection."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from workshop_api import worker_health as health


def test_worker_probe_rejects_stale_future_dead_wrong_scope_and_invalid_marker(tmp_path,monkeypatch):
    path=tmp_path/"worker.json"
    checks=[]
    monkeypatch.setattr(health,"time",SimpleNamespace(monotonic=lambda:100.0))

    def kill(pid,signal):
        assert signal==0
        checks.append(pid)
        if pid==999:
            raise ProcessLookupError

    monkeypatch.setattr(health,"os",SimpleNamespace(name="posix",kill=kill))
    good={"scope":"image_video","pid":123,"monotonic":99.0,"ready":True}
    def write(**changes):
        path.write_text(json.dumps({**good,**changes}),encoding="utf-8")

    assert not health.check_worker_probe("image_video","live",path=path)
    write()
    assert health.check_worker_probe("image_video","live",path=path)
    assert health.check_worker_probe("image_video","ready",path=path)
    assert not health.check_worker_probe("text","ready",path=path)
    assert not health.check_worker_probe("image_video","unknown",path=path)
    write(ready=False)
    assert health.check_worker_probe("image_video","live",path=path)
    assert not health.check_worker_probe("image_video","ready",path=path)
    write(monotonic=70)
    assert health.check_worker_probe("image_video","ready",path=path)
    for changes in (
        {"monotonic":69.99},{"monotonic":101},{"monotonic":float("nan")},
        {"monotonic":float("inf")},{"monotonic":True},{"ready":"yes"},
        {"scope":"text"},{"pid":0},{"pid":True},{"extra":"unexpected"},
    ):
        checks.clear()
        write(**changes)
        assert not health.check_worker_probe("image_video","live",path=path)
        assert not checks
    write(pid=999)
    assert not health.check_worker_probe("image_video","ready",path=path)
    write()
    checks.clear()
    monkeypatch.setattr(health,"os",SimpleNamespace(name="nt",kill=kill))
    assert not health.check_worker_probe("image_video","live",path=path)
    assert not checks
    path.write_text("not-json",encoding="utf-8")
    assert not health.check_worker_probe("image_video","ready",path=path)
    path.write_text(" "*1025,encoding="utf-8")
    assert not health.check_worker_probe("image_video","ready",path=path)
    with pytest.raises(ValueError):
        health.marker_path("invalid_scope")
    assert health.marker_path("image_video") != health.marker_path("text")


def test_worker_monitor_tracks_dependency_timeout_recovery_and_shutdown(tmp_path,monkeypatch):
    path=tmp_path/"worker.json"
    monkeypatch.setattr(health,"PROBE_TIMEOUT_SECONDS",0.03)
    monkeypatch.setattr(health,"PROBE_INTERVAL_SECONDS",0.02)

    async def scenario():
        stop=asyncio.Event()
        timed_out=asyncio.Event()
        state={"mode":"down"}
        calls=[]

        async def checker():
            mode=state["mode"]
            calls.append(mode)
            if mode=="down":
                raise OSError("synthetic dependency down")
            if mode=="slow":
                try:
                    await asyncio.sleep(60)
                finally:
                    timed_out.set()

        async def wait_for_ready(value):
            async with asyncio.timeout(1):
                while not (
                    health.check_worker_probe("image_video","live",path=path)
                    and health.check_worker_probe("image_video","ready",path=path)==value
                ):
                    await asyncio.sleep(0.005)
        task=asyncio.create_task(health.run_worker_monitor(stop,"image_video",checker,path=path))
        try:
            await wait_for_ready(False)
            state["mode"]="up"
            await wait_for_ready(True)
            state["mode"]="slow"
            await asyncio.wait_for(timed_out.wait(),1)
            await wait_for_ready(False)
            state["mode"]="up"
            await wait_for_ready(True)
            assert {"down","up","slow"}<=set(calls)
        finally:
            stop.set()
            await asyncio.wait_for(task,1)
        assert not path.exists() and list(tmp_path.iterdir())==[]
        assert not health.check_worker_probe("image_video","live",path=path)

    asyncio.run(scenario())
