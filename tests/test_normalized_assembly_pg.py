import asyncio
from uuid import uuid4

import pytest
from pydantic import ValidationError
from test_generation_queue_pg import change, prepare

from workshop_api.db import AsyncDatabase
from workshop_api.normalized_assembly import (
    AssemblyError,
    Manifest,
    NormalizedAssembly,
    RigProfile,
)

pytest_plugins = ("test_postgresql_expand",)


def instance(id_, asset, source="workspace", **extra):
    return {"id": id_, "assetId": str(asset), "source": source, **extra}


def scene(*items):
    return Manifest.model_validate({"schemaVersion": 1, "instances": items})


def seed(dsn, workspace, second_team, model, foreign, robot):
    change(dsn, "INSERT INTO team_workspaces VALUES (%s,'event','second',now())", second_team)
    for scope, ref in ((workspace, model), (second_team, foreign)):
        change(dsn, """
            INSERT INTO assets (
                id, workspace_id, created_by, source, kind, state, name, bucket, model_key,
                format, size_bytes, checksum, preview_status, created_at, updated_at
            ) VALUES (%s,%s,'actor','upload','single','saved','tool','private-test',%s,
                      'glb',100,%s,'absent',now(),now())
        """, ref, scope, str(ref), "a"*64)
    vendor, category = uuid4(), uuid4()
    change(dsn, """
        INSERT INTO common_configs (id,config_group,config_key,value_json,created_at,updated_at,updated_by)
        VALUES (%s,'robot_library.vendor','acme','{}',now(),now(),'fixture'),
               (%s,'robot_library.category','arm','{}',now(),now(),'fixture')
    """, vendor, category)
    change(dsn, """
        INSERT INTO robot_library_assets (
            id,vendor_config_id,category_config_id,model_name,status,uploaded_by,bucket,
            model_key,format,size_bytes,checksum,preview_keys,created_at,updated_at
        ) VALUES (%s,%s,%s,'arm','published','actor','private-test','robot.urdf','urdf',
                  100,%s,'{}',now(),now())
    """, robot, vendor, category, "b"*64)


def test_reserve_and_existing_immutable_document_checks(db_urls):
    dsn, url, workspace = prepare(db_urls)
    model, foreign, robot, second = (uuid4() for _ in range(4))
    seed(dsn, workspace, second, model, foreign, robot)
    ident = uuid4()

    async def exercise():
        db = AsyncDatabase(url, allow_local_plaintext=True)
        try:
            repo = NormalizedAssembly(db, bucket="private-test")
            m = scene(
                instance("arm", robot, "library", joints={"axis": 0.2}),
                instance("tool", model, parentId="arm", linkId="flange"),
            )
            profiles = {("library", robot): RigProfile(
                "b"*64, frozenset({"root", "flange"}), {"axis": (-1, 1)},
            )}
            req = dict(workspace_id=workspace, actor_id="actor", assembly_id=ident, name=" Cell ",
                       manifest=m, profiles=profiles)
            a, b = await asyncio.gather(repo.reserve(**req), repo.reserve(**req))
            assert a == b and a.state == "staging"
            assert change(dsn, """
                SELECT state, kind, name, format, checksum, model_key FROM assets WHERE id=%s
            """, ident) == [(
                "staging", "assembly", "ASSEMBLY-Cell", "assembly_json", a.checksum,
                f"robotic_workshop/workspaces/{workspace}/assets/{ident}/assembly.json",
            )]
            with pytest.raises(AssemblyError):
                await repo.reserve(**(req | {"name": "different"}))
            with pytest.raises(AssemblyError):
                await repo.reserve(**(req | {"actor_id": "different"}))
            with pytest.raises(AssemblyError):
                await repo.reserve(**(req | {"assembly_id": uuid4(), "manifest": scene(
                    instance("foreign", foreign),
                )}))
            with pytest.raises(AssemblyError):
                await repo.reserve(**(req | {"assembly_id": uuid4(), "manifest": scene(
                    instance("nested", ident),
                )}))

            # Only simulate publication to check existing read permission, no storage writer.
            change(dsn, "UPDATE assets SET state='saved' WHERE id=%s", ident)
            change(dsn, "UPDATE assets SET deleted_at=now() WHERE id=%s", model)
            change(dsn, "UPDATE robot_library_assets SET status='unlisted' WHERE id=%s", robot)
            read = dict(workspace_id=workspace, assembly_id=ident, stored_bytes=a.manifest_bytes,
                        profiles=profiles)
            assert await repo.validate_existing(**read) == m
            with pytest.raises(AssemblyError):
                await repo.reserve(**(req | {"assembly_id": uuid4()}))
            with pytest.raises(AssemblyError):
                await repo.validate_existing(**(read | {"workspace_id": second}))
            with pytest.raises(AssemblyError):
                await repo.validate_existing(**(read | {"stored_bytes": a.manifest_bytes + b" "}))
            change(dsn, "UPDATE robot_library_assets SET status='draft' WHERE id=%s", robot)
            with pytest.raises(AssemblyError):
                await repo.validate_existing(**read)
        finally:
            await db.dispose()

    asyncio.run(exercise())


def test_rejects_invalid_rig_bounds_hierarchy_and_source_budget(db_urls):
    dsn, url, workspace = prepare(db_urls)
    model, foreign, robot, second = (uuid4() for _ in range(4))
    seed(dsn, workspace, second, model, foreign, robot)

    async def exercise():
        db = AsyncDatabase(url, allow_local_plaintext=True)
        try:
            repo = NormalizedAssembly(db, bucket="private-test")
            profiles = {("library", robot): RigProfile("b"*64, frozenset({"ok"}), {"axis": (-1, 1)})}
            cases = [
                (scene(instance("a",model), instance("a",model)), profiles),
                (scene(instance("a",model,parentId="a",linkId="ok")), profiles),
                (scene(instance("a",model,parentId="x",linkId="ok")), profiles),
                (scene(instance("a",model,linkId="ok")), profiles),
                (scene(instance("a",robot,"library",scaleXYZ=(2,2,2))), profiles),
                (scene(instance("a",robot,"library",joints={"missing":0})), profiles),
                (scene(instance("a",robot,"library",joints={"axis":2})), profiles),
                (scene(instance("a",robot,"library",joints={"axis":0})), {}),
                (scene(instance("a",robot,"library"),instance("b",model,parentId="a",linkId="bad")),
                 profiles),
                (scene(instance("a",robot)), profiles),
            ]
            for m, rig in cases:
                with pytest.raises(AssemblyError):
                    await repo.reserve(
                        workspace_id=workspace, actor_id="actor", assembly_id=uuid4(),
                        name="test", manifest=m, profiles=rig,
                    )
            change(dsn, "UPDATE assets SET size_bytes=%s WHERE id=%s", 64*1024**2+1, model)
            with pytest.raises(AssemblyError, match="source budget"):
                await repo.reserve(
                    workspace_id=workspace, actor_id="actor", assembly_id=uuid4(),
                    name="test", manifest=scene(instance("a",model)),
                )
            assert change(dsn, "SELECT count(*) FROM assets WHERE state='staging'") == [(0,)]
        finally:
            await db.dispose()

    asyncio.run(exercise())


@pytest.mark.parametrize("overrides", [
    {"assetVersion": 2}, {"positionMm": (None, 0, 0)}, {"positionMm": (-100001, 0, 0)},
    {"rotationDeg": (float("inf"), 0, 0)}, {"scaleXYZ": (1, 0, 1)},
    {"joints": {"axis": "1"}}, {"joints": {"axis": True}},
])
def test_schema_rejects_legacy_version_and_invalid_transforms(overrides):
    with pytest.raises(ValidationError):
        scene(instance("a", uuid4(), **overrides))
