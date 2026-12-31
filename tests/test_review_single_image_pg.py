"""Single-image provider mask contract audit at the real multipart/DB boundary."""
import asyncio
import base64
import hashlib
import io
import json
from uuid import uuid4

import httpx
from PIL import Image
from test_generation_schema122_pg import MemoryStore
from workbench_fixtures import alembic
from workbench_fixtures import dsn as dsn

from workshop_api.app import create_workbench_app, identity_dependency
from workshop_api.db import WorkbenchDatabase
from workshop_api.generation_routes import generation_router
from workshop_api.generation_service import GenerationService, row, run
from workshop_api.platform.identity import OfficialClaims, OfficialIdentityAdapter


def encoded(img, format, **kwargs):
    stream = io.BytesIO()
    img.save(stream, format, **kwargs)
    return stream.getvalue()


def test_single_image_submit_real_http_pg_mask_matrix(dsn):
    alembic(dsn, "upgrade", "head")
    async def scenario():
        db = WorkbenchDatabase(dsn, allow_local_plaintext=True)
        store = MemoryStore()
        svc = GenerationService(db, store, callback_enabled=True)
        async def verify(token):
            return OfficialClaims("tester", "test-identity") if token == "fixture-token" else None
        identity = OfficialIdentityAdapter(db, verify)
        app = create_workbench_app(db, origin="https://workbench.invalid", identity=identity,
            routers=[generation_router(svc, identity_dependency(identity))])
        wxh = (64,48)
        source_png = encoded(Image.new("RGB", wxh, (100,120,140)), "PNG")
        source_jpg = encoded(Image.new("RGB", wxh, (100,120,140)), "JPEG")
        exif = Image.Exif()
        exif[274] = 6
        rotated_jpg = encoded(Image.new("RGB", wxh), "JPEG", exif=exif)
        def mask(size, value, mode="L"):
            image = Image.new(mode, size, 0)
            image.putpixel((size[0]//2, size[1]//2),value)
            return encoded(image,"PNG")
        normal = mask(wxh,255)
        cases = [
            ("png_ok",source_png,"image/png",wxh,normal,0),
            ("jpg_ok",source_jpg,"image/jpeg",wxh,normal,0),
            ("binary_one",source_png,"image/png",wxh,mask(wxh,1),0),
            ("soft_gray",source_png,"image/png",wxh,mask(wxh,128),422),
            ("rgb_mask",source_png,"image/png",wxh,mask(wxh,(255,255,255),"RGB"),422),
            ("one_bit_mask",source_png,"image/png",wxh,mask(wxh,1,"1"),422),
            ("alpha_mask", source_png,"image/png",wxh,mask(wxh,(0,0,0,255),"RGBA"),422),
            ("empty_mask",source_png,"image/png",wxh,mask(wxh,0),422),
            ("dimension_mismatch",source_png,"image/png",wxh,mask((32,24),255),422),
            ("rotated_wrong",rotated_jpg,"image/jpeg",wxh,normal,422),
            ("rotated_right",rotated_jpg,"image/jpeg",(48,64),mask((48,64),255),0),
        ]
        try:
            async with db.transaction() as tx:
                await run(tx,"""INSERT INTO workbench.team_workspaces(team_id,team_name,members,updated_by)
                  VALUES('TEST','Test','[{"nt":"tester","username":"Tester"}]'::jsonb,'tester')""")
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                    base_url="https://workbench.invalid",headers={"Authorization":"Bearer fixture-token"}) as client:
                    for name,source,mime,size,m,expected in cases:
                        response = await client.post("/api/workbench/v1/job/create",files=[
                            ("requestId",(None,str(uuid4()))),("name",(None,name)),("sourceType",(None,"image")),
                            ("mediaSha256",(None,hashlib.sha256(source).hexdigest())),
                            ("selection",("selection.json",json.dumps(dict(width=size[0],height=size[1],
                                maskBase64=base64.b64encode(m).decode())), "application/json")),
                            ("file",("photo.png" if mime=="image/png" else "photo.jpg",source,mime)),
                        ])
                        body=response.json()
                        print(name, response.status_code, body.get("code"), body.get("message"))
                        assert body["code"]==expected,body
                        if expected==0:
                            assert body["data"]["phase"]=="queued"
                    async with db.transaction() as tx:
                        successful = await row(tx,"SELECT count(*) AS n FROM workbench.generation_jobs WHERE input_state='ready'")
                        attempts = await row(tx,"SELECT count(*) AS n FROM workbench.job_execute_log")
                        assert successful["n"]==attempts["n"]==4
                        result = await row(tx,"SELECT input_payload FROM workbench.generation_jobs WHERE name='SINGLE-binary_one'")
                    payload = result["input_payload"]
                    stored = store.objects[payload["selectionKey"]].data
                    assert hashlib.sha256(stored).hexdigest() == payload["selectionSha256"]
                    binary = Image.open(io.BytesIO(base64.b64decode(json.loads(stored)["maskBase64"])))
                    assert binary.getextrema() == (0,255) and binary.getpixel((32,24)) == 255
        finally:
            await db.dispose()
    asyncio.run(scenario())
