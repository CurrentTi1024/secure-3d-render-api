"""Deployment entry points for the explicitly configured Workshop V2.3 service.

API: uvicorn workshop_api.v23_bootstrap:create_app --factory
Worker: python -m workshop_api.v23_bootstrap --scope image_video|text

Official website and Text2CAD adapters are intentionally supplied by the deployment.
Missing adapters fail closed instead of granting access or guessing an upstream contract.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import os
import shutil
import signal

import httpx

from .db import V23_WORKER_PROFILE, V23Database
from .render_client_v1 import PostRenderClient
from .v23_app import create_v23_app, identity_dependency
from .v23_generation import GenerationV23Service, row
from .v23_generation_input import FFprobeDecoder
from .v23_generation_routes import generation_v23_router
from .v23_generation_worker import GenerationV23Worker, Image2CADProvider
from .v23_platform.identity import OfficialIdentityAdapter
from .v23_platform.metadata import create_metadata_router
from .v23_preflight import assert_legacy_cutover
from .v23_storage import V23ObjectStore
from .v24_callback import CallbackNetwork, create_callback_router
from .v24_generation_worker import (
    GenerationV24Worker,
    Image2CADCallbackProvider,
    Text2CADCallbackProvider,
)
from .v24_prompt_check import PromptChecker


def required(name):
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required Workshop configuration: {name}")
    return value


def local_test():
    return os.getenv("WORKSHOP_V23_LOCAL_TEST") == "1"


def load_factory(name, *, optional=False):
    target = os.getenv(name, "").strip()
    if not target and optional:
        return None
    if not target or target.count(":") != 1:
        raise RuntimeError(f"Configure {name} as a deployment-owned module:factory.")
    module, attribute = target.split(":")
    factory = getattr(importlib.import_module(module), attribute)
    if not callable(factory):
        raise RuntimeError(f"Invalid factory: {name}")
    return factory()


def database(*, worker=False):
    options = {
        "ca_file": os.getenv("PG_CA_FILE") or None,
        "allow_local_plaintext": local_test(),
    }
    if worker:
        options["profile"] = V23_WORKER_PROFILE
    return V23Database(required("DATABASE_URL"), **options)


def storage():
    return V23ObjectStore.configure(
        endpoint=required("MINIO_ENDPOINT_URL"),
        bucket=required("MINIO_BUCKET"),
        access_key=required("MINIO_ACCESS_KEY"),
        secret_key=required("MINIO_SECRET_KEY"),
        region=os.getenv("MINIO_REGION", "us-east-1"),
        ca_file=os.getenv("MINIO_CA_BUNDLE") or None,
        allow_loopback_http=local_test(),
    )


class SyncClientResource:
    def __init__(self, client):
        self.client = client

    async def aclose(self):
        await asyncio.to_thread(self.client.close)


def image_protocol():
    protocol = os.getenv("IMAGE_CAD_PROTOCOL", "receipt_v23").strip()
    if protocol not in {"receipt_v23", "callback_v24"}:
        raise RuntimeError("Invalid IMAGE_CAD_PROTOCOL.")
    return protocol


def text_protocol():
    protocol = os.getenv("TEXT_CAD_PROTOCOL", "receipt_v23").strip()
    if protocol not in {"receipt_v23", "callback_v24"}:
        raise RuntimeError("Invalid TEXT_CAD_PROTOCOL.")
    return protocol


async def assert_source_protocol(db, scope):
    expected = text_protocol() if scope == "text" else image_protocol()
    async with db.transaction() as c:
        cfg = await row(
            c,
            "SELECT provider_protocol FROM workshop.job_runtime_config WHERE scope=:scope",
            scope=scope,
        )
        if not cfg or cfg["provider_protocol"] != expected:
            raise RuntimeError(f"Generation protocol configuration mismatch: {scope}.")


async def assert_image_protocol(db):
    await assert_source_protocol(db, "image_video")


def make_generation(db, objects, *, prompt_checker=None):
    ffprobe = required("FFPROBE_PATH")
    executable = shutil.which(ffprobe)
    if not executable:
        raise RuntimeError("FFPROBE_PATH does not resolve to an installed ffprobe.")
    spool_dir = os.getenv("WORKSHOP_SPOOL_DIR") or None
    decoder = FFprobeDecoder(executable, spool_dir=spool_dir)
    text_factory = os.getenv("WORKSHOP_TEXT_PROVIDER_FACTORY", "").strip()
    if text_factory and text_protocol() == "receipt_v23":
        if text_factory.count(":") != 1:
            raise RuntimeError("Invalid WORKSHOP_TEXT_PROVIDER_FACTORY.")
        module, attribute = text_factory.split(":")
        if not callable(getattr(importlib.import_module(module), attribute)):
            raise RuntimeError("Invalid WORKSHOP_TEXT_PROVIDER_FACTORY.")
    return GenerationV23Service(
        db,
        objects,
        video_decoder=decoder,
        spool_dir=spool_dir,
        text_enabled=bool(text_factory) or text_protocol() == "callback_v24",
        text_callback_enabled=text_protocol() == "callback_v24",
        callback_enabled=image_protocol() == "callback_v24",
        prompt_check_required=True,
        prompt_checker=prompt_checker,
    )


def create_app():
    """Public HTTP app, with no legacy or insecure compatibility route registration."""
    from .v23_platform.editor import create_editor_router
    from .v23_platform.surface_cut import create_surface_cut_router

    origin = required("WORKSHOP_ORIGIN")
    verifier = load_factory("WORKSHOP_IDENTITY_FACTORY")
    if not callable(verifier):
        raise RuntimeError("Official identity factory must return an async token verifier.")
    # This is independently configured; no browser credential is handed to the upstream.
    required("IMAGE_CAD_URL")
    db = database()
    objects = storage()
    identity = OfficialIdentityAdapter(db, verifier)
    render_http = httpx.Client(
        timeout=httpx.Timeout(45, connect=3, pool=3),
        limits=httpx.Limits(max_connections=4, max_keepalive_connections=4),
        trust_env=False,
    )
    renderer = PostRenderClient(
        render_http,
        origin=required("RENDER_URL"),
        token=required("WORKER_TOKEN"),
        canonical=True,
        strict=os.getenv("WORKSHOP_RENDER_V24_STRICT", "0") == "1",
        hard_deadline=True,
    )
    check_origin = os.getenv("TEXT_CAD_PROMPT_CHECK_URL", "").strip()
    prompt_checker = (
        PromptChecker(check_origin, allow_loopback=local_test()) if check_origin else None
    )
    generation = make_generation(db, objects, prompt_checker=prompt_checker)
    image_enabled = image_protocol() == "callback_v24"
    text_enabled = text_protocol() == "callback_v24"
    if text_enabled:
        required("TEXT_CAD_URL")
    image_peers = (
        (
            os.getenv("IMAGE_CAD_CALLBACK_TRUSTED_CIDRS", "").strip()
            or os.getenv("WORKSHOP_CALLBACK_TRUSTED_CIDRS", "").strip()
        )
        if image_enabled
        else ""
    )
    text_peers = required("TEXT_CAD_CALLBACK_TRUSTED_CIDRS") if text_enabled else ""
    if image_enabled and not image_peers:
        raise RuntimeError("Missing IMAGE_CAD_CALLBACK_TRUSTED_CIDRS.")
    callback_enabled = image_enabled or text_enabled
    callback_network = (
        CallbackNetwork(image_cidrs=image_peers, text_cidrs=text_peers)
        if callback_enabled
        else None
    )
    surface_cut_enabled = os.getenv("WORKSHOP_SURFACE_EDIT") == "1"
    routers = [
        generation_v23_router(generation, identity_dependency(identity)),
        create_metadata_router(db, identity, objects, surface_cut_enabled=surface_cut_enabled),
        create_surface_cut_router(db, identity, objects, renderer, enabled=surface_cut_enabled),
        create_editor_router(
            db,
            identity,
            objects,
            renderer,
            seven_views=os.getenv("WORKSHOP_SEVEN_VIEWS", "1") == "1",
        ),
    ]

    if callback_enabled:
        routers.append(create_callback_router(generation))

    async def readiness():
        await assert_image_protocol(db)
        await assert_source_protocol(db, "text")
        await assert_legacy_cutover(
            db,
            os.getenv("WORKSHOP_LEGACY_CUTOVER_EVIDENCE"),
            report_path=os.getenv("WORKSHOP_LEGACY_CUTOVER_REPORT"),
        )

    return create_v23_app(
        db,
        origin=origin,
        identity=identity,
        routers=routers,
        resources=(
            objects,
            SyncClientResource(render_http),
            *([prompt_checker] if prompt_checker else []),
        ),
        readiness_checker=readiness,
        callback_network=callback_network,
    )


async def run_worker(scope):
    db = database(worker=True)
    objects = storage()
    provider = None
    try:
        await db.check_schema()
        await assert_source_protocol(db, scope)
        await assert_legacy_cutover(
            db,
            os.getenv("WORKSHOP_LEGACY_CUTOVER_EVIDENCE"),
            report_path=os.getenv("WORKSHOP_LEGACY_CUTOVER_REPORT"),
        )
        generation = make_generation(db, objects)
        worker_type = GenerationV23Worker
        if scope == "image_video":
            # Must be enabled only after upstream proves durable duration-bounded exact replay.
            if generation.callback_enabled:
                worker_type = GenerationV24Worker
            provider_type = (
                Image2CADCallbackProvider if generation.callback_enabled else Image2CADProvider
            )
            provider = provider_type(
                required("IMAGE_CAD_URL"),
                durable_exact_replay=os.getenv("IMAGE_CAD_DURABLE_REPLAY") == "1",
                allow_loopback=local_test(),
            )
        elif scope == "text":
            if generation.text_callback_enabled:
                worker_type = GenerationV24Worker
                provider = Text2CADCallbackProvider(
                    required("TEXT_CAD_URL"), allow_loopback=local_test()
                )
            else:
                provider = load_factory("WORKSHOP_TEXT_PROVIDER_FACTORY")
        else:
            raise RuntimeError("Invalid worker scope.")

        async def maintenance():
            from .v23_platform.garbage import collect_asset_garbage

            return await collect_asset_garbage(db, objects, limit=1)

        worker = worker_type(
            generation,
            provider,
            scope=scope,
            maintenance=maintenance if scope == "image_video" else None,
        )
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, stop.set)
            except NotImplementedError:
                # Windows local verification only; production workers use Linux containers.
                signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
        await worker.serve(stop)
    finally:
        if provider is not None and hasattr(provider, "aclose"):
            await provider.aclose()
        await objects.aclose()
        await db.dispose()


def main():
    args = argparse.ArgumentParser()
    args.add_argument("--scope", required=True, choices=("image_video", "text"))
    asyncio.run(run_worker(args.parse_args().scope))


if __name__ == "__main__":
    main()
