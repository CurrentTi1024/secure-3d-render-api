"""Private process-local Kubernetes worker probes.

Heartbeat proves event-loop progress, not that an AI job completed. Readiness is
sampled through the existing database pool. Probe commands only read the marker.
"""
import argparse
import asyncio
import json
import math
import os
import tempfile
import time
from pathlib import Path

SCOPES = ("image_video", "text")
PROBE_INTERVAL_SECONDS = 5
PROBE_TIMEOUT_SECONDS = 3
MAX_HEARTBEAT_AGE_SECONDS = 30


def marker_path(scope):
    if scope not in SCOPES:
        raise ValueError("Unknown worker scope.")
    return Path(tempfile.gettempdir()) / f"workbench-worker-health-{scope}.json"


def clear_marker(scope):
    marker_path(scope).unlink(missing_ok=True)


def _publish(path, scope, ready):
    payload = {
        "scope": scope, "pid": os.getpid(),
        "monotonic": time.monotonic(), "ready": ready,
    }
    temp = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent,
            prefix=path.name+".", delete=False,
        ) as handle:
            temp = Path(handle.name)
            json.dump(payload, handle, separators=(",", ":"))
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


async def run_worker_monitor(stop, scope, checker, *, path=None):
    path = Path(path) if path is not None else marker_path(scope)
    try:
        while not stop.is_set():
            ready = False
            try:
                async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
                    await checker()
                ready = True
            except Exception:
                # Dependency outage makes this worker unready, not dead.
                pass
            if stop.is_set():
                break
            _publish(path, scope, ready)
            try:
                await asyncio.wait_for(stop.wait(), timeout=PROBE_INTERVAL_SECONDS)
            except TimeoutError:
                pass
    finally:
        path.unlink(missing_ok=True)


def check_worker_probe(scope, probe, *, path=None):
    if scope not in SCOPES or probe not in ("live", "ready"):
        return False
    path = Path(path) if path is not None else marker_path(scope)
    try:
        with path.open(encoding="utf-8") as handle:
            raw = handle.read(1025)
        if len(raw) > 1024:
            return False
        data = json.loads(raw)
        if type(data) is not dict or set(data) != {"scope", "pid", "monotonic", "ready"}:
            return False
        if (data["scope"] != scope or type(data["pid"]) is not int or data["pid"] <= 0
                or type(data["monotonic"]) not in (int, float)
                or not math.isfinite(data["monotonic"]) or type(data["ready"]) is not bool):
            return False
        age = time.monotonic() - data["monotonic"]
        if not 0 <= age <= MAX_HEARTBEAT_AGE_SECONDS:
            return False
        # Signal 0 is a non-mutating existence check on Linux/POSIX only.
        if os.name != "posix":
            return False
        os.kill(data["pid"], 0)
        return probe == "live" or data["ready"]
    except (OSError, ValueError, OverflowError, UnicodeError):
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", required=True, choices=SCOPES)
    parser.add_argument("--probe", required=True, choices=("live", "ready"))
    args = parser.parse_args()
    raise SystemExit(0 if check_worker_probe(args.scope, args.probe) else 1)


if __name__ == "__main__":
    main()
