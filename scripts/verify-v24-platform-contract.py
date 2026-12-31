"""Validate only canonical Workbench routes, not historical producer examples."""
import argparse
import json
from pathlib import Path

from fastapi import FastAPI, Request
from jsonschema import Draft202012Validator, FormatChecker
from openapi_spec_validator import validate
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

from workshop_api.generation_routes import generation_router
from workshop_api.platform.editor import create_editor_router
from workshop_api.platform.metadata import create_metadata_router
from workshop_api.platform.roles import create_role_router
from workshop_api.platform.surface_cut import create_surface_cut_router
from workshop_api.platform.teams import create_team_router
from workshop_api.v24_callback import create_callback_router

parser = argparse.ArgumentParser()
parser.add_argument("--refresh-request-schemas", action="store_true")
args = parser.parse_args()
path = Path(__file__).resolve().parents[1] / "docs/v2.4/Workshop_Platform_API_v2.4.openapi.json"
doc = json.loads(path.read_text(encoding="utf-8"))


async def principal(request: Request):
    raise AssertionError("Schema inspection may not perform identity calls.")


app = FastAPI()
for router in (
    create_metadata_router(None, principal),
    create_editor_router(None, principal, None, None),
    create_role_router(None, principal),
    create_team_router(None, principal),
    create_surface_cut_router(None, principal, None, None),
    generation_router(None, principal),
    create_callback_router(None),
):
    app.include_router(router)
mounted = app.openapi()
paths = doc["paths"]
health = {"/health/live", "/health/ready"}
assert set(paths) == set(mounted["paths"]) | health
public = {p for p in paths if p.startswith("/api/workbench/v1/") and "/internal/" not in p}
assert len(public) == 40
assert all(set(paths[p]) == {"post"} for p in set(paths)-health)
assert all(set(paths[p]) == {"get"} for p in health)


def normalized(x):
    if isinstance(x, dict):
        return {k: v.replace("#/components/schemas/", "#/components/schemas/Req_")
                if k == "$ref" and v.startswith("#/components/schemas/")
                else normalized(v) for k, v in x.items()}
    if isinstance(x, list):
        return [normalized(v) for v in x]
    return x


for route, methods in mounted["paths"].items():
    operation = methods["post"]
    if "requestBody" in operation:
        expected = normalized(operation["requestBody"])
        if args.refresh_request_schemas:
            paths[route]["post"]["requestBody"] = expected
        else:
            assert paths[route]["post"]["requestBody"] == expected, route
for name, schema in mounted["components"]["schemas"].items():
    if args.refresh_request_schemas:
        doc["components"]["schemas"]["Req_"+name] = normalized(schema)
    elif "Req_"+name in doc["components"]["schemas"]:
        assert doc["components"]["schemas"]["Req_"+name] == normalized(schema), name
validate(doc)
if args.refresh_request_schemas:
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
base = "urn:workbench:internal:v24"
registry = Registry().with_resource(base, Resource.from_contents(doc, default_specification=DRAFT202012))


def check(schema, data, expected=True):
    validator = Draft202012Validator({"$id": base, "components": doc["components"], **schema},
                                    registry=registry, format_checker=FormatChecker())
    assert validator.is_valid(data) == expected, (schema, data)


def request(route, data, expected=True):
    schema = paths["/api/workbench/v1/"+route]["post"]["requestBody"]["content"]["application/json"]["schema"]
    check(schema, data, expected)


uid = "00000000-0000-4000-8000-000000000002"
multi_view = {"width": 3, "height": 4, "maskBase64": "QUJDREVGR0hJ", "mediaSha256": "a"*64}
multi = {"requestId": uid, "name": "Fixture", "sourceType": "image",
         "selection":{"views":[multi_view, {**multi_view,"mediaSha256":"b"*64}]},
         "file":["fixture1.png","fixture2.png"]}
generate = {"$ref":"#/components/schemas/Job_GenerateRequest"}
check(generate,multi)
check(generate,{**multi,"mediaSha256":"c"*64},False)
check(generate,{**multi,"file":["fixture1.png"]},False)
check(generate,{**multi,"sourceType":"video"},False)
check(generate,{**multi,"selection":{"views":[multi_view]}},False)
request("asset/download", {"assetId": uid, "expectedRevision": 1})
request("asset/download", {"assetId": uid, "expectedRevision": -1}, False)
request("asset/list", {"scope": "single", "includeDeleted": True})
instance48=[{"id":f"model{i}","assetId":uid,"assetRevision":0} for i in range(48)]
request("editor/frame", {"frameSeq":1,"scene":{"instances":instance48}})
request("editor/frame", {"frameSeq":1,"scene":{"instances":[*instance48,{"id":"extra","assetId":uid,"assetRevision":0}]}}, False)
assert doc["components"]["schemas"]["AccessContext"]["properties"]["editorLimits"]["properties"]["maxSceneInstances"]["maximum"] == 48
assert doc["components"]["schemas"]["Editor_EditorOpenResult"]["properties"]["sources"]["maxItems"] == 48
request("asset/detail", {"assetId": uid, "includeDeleted": True})
request("team/set-readonly", {"teamId": "T001", "expectedUpdatedAt": "2026-12-28T00:00:00Z",
                             "expectedReadOnly": False, "readOnly": True})
request("team/set-readonly", {"id": uid, "expectedUpdateTime": "2026-12-28T00:00:00Z",
                             "expectedReadOnly": False, "readOnly": True}, False)
request("config/upsert", {"requestId": uid, "group": "workbench_policy",
                         "key": "global_read_only", "value": True})
request("runtime/update", {"requestId": uid, "scope": "text", "expectedUpdatedAt": "2026-12-28T00:00:00Z",
                           "changes": {"maxActive": 3}})
request("runtime/update", {"requestId": uid, "scope": "text", "expectedUpdatedAt": "2026-12-28T00:00:00Z",
                           "changes": {"providerProtocol": "receipt_v23"}}, False)
request("job/text-create", {"conversationId": uid, "requestId": uid,
                            "name": "Fixture", "messages": [{"role": "user", "content": "fixture"}]})
request("job/text-create", {"requestId": uid, "name": "Fixture", "prompt": "fixture",
                            "options": {"format": "urdf"}})
check({"$ref": "#/components/schemas/PromptVerdict"}, {"stage": "passed", "passed": True, "feedback": ""})
check({"$ref": "#/components/schemas/PromptVerdict"}, {"stage": "passed", "passed": True, "feedback": "bad"}, False)
print("PASS: 40 public POST, private callback, two private GET and runtime request schema parity.")
