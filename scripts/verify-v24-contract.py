from __future__ import annotations
import copy
import hashlib
import json
from pathlib import Path
from jsonschema import Draft202012Validator, FormatChecker, ValidationError
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

doc_path = Path(__file__).resolve().parents[1] / "docs/v2.4/Image2CAD_API_v2.4.openapi.json"
doc = json.loads(doc_path.read_text(encoding="utf-8"))
base = "urn:workshop:image2cad:v2.4"
registry = Registry().with_resource(base, Resource.from_contents(doc, default_specification=DRAFT202012))
def validator(schema):
    root = {"$schema":"https://json-schema.org/draft/2020-12/schema", "$id":base, "components":doc["components"], **schema}
    Draft202012Validator.check_schema(root)
    return Draft202012Validator(root, registry=registry, format_checker=FormatChecker())
for schema in doc["components"]["schemas"].values():
    Draft202012Validator.check_schema(schema)
count=0
for path, methods in doc["paths"].items():
    assert set(methods)=={"post"}, path
    op=methods["post"]
    for section in [op.get("requestBody",{}), *op["responses"].values()]:
        for mime, content in section.get("content",{}).items():
            if "schema" not in content: continue
            v=validator(content["schema"])
            examples=([content["example"]] if "example" in content else []) + [x["value"] for x in content.get("examples",{}).values() if "value" in x]
            for ex in examples:
                try: v.validate(ex)
                except ValidationError as exc: raise AssertionError(f"{path} {mime} {exc.message}") from exc
                count+=1
schemas=doc["components"]["schemas"]
callback=doc["paths"]["/api/workbench/v1/internal/job-callback"]["post"]["requestBody"]["content"]["application/json"]["examples"]
execute=doc["paths"]["/api/image2cad/v1/reconstruction/execute"]["post"]["requestBody"]["content"]["application/json"]["example"]
canon={k: v for k,v in execute.items() if k!="dispatchId"}
sha=hashlib.sha256(json.dumps(canon,sort_keys=True,separators=(",",":"),ensure_ascii=True).encode()).hexdigest()
assert sha==callback["claim"]["value"]["requestSha256"]
keys=[execute["output"]["modelKey"],*execute["output"]["views"].values(),execute["output"]["receiptKey"]]
assert len(set(keys))==9
assert len(doc["paths"])==14
def negative(schema_name, val):
    v=validator({"$ref":"#/components/schemas/"+schema_name})
    assert not v.is_valid(val), schema_name
# The current producer expects a text form field, not a filename-bearing Blob.
segment=doc["paths"]["/api/image2cad/v1/image/segment"]["post"]["requestBody"]["content"]["multipart/form-data"]["example"]
parsed_points=json.loads(segment["points"])
assert validator(schemas["ImageSegmentRequest"]["properties"]["points"]["contentSchema"]).is_valid(parsed_points)
negative("ImageSegmentRequest", {**segment, "points": parsed_points})
success=copy.deepcopy(callback["succeeded"]["value"])
bad=copy.deepcopy(success); bad["files"][1]["bytes"]=9*1024*1024; negative("CallbackEvent",bad)
bad=copy.deepcopy(success); bad["files"][2]=copy.deepcopy(bad["files"][1]); negative("CallbackEvent",bad)
bad=copy.deepcopy(success); bad["files"]=bad["files"][:-1]; negative("CallbackEvent",bad)
bad=copy.deepcopy(callback["claim"]["value"]); bad.pop("dispatchId"); negative("CallbackEvent",bad)
bad=copy.deepcopy(callback["claim"]["value"]); bad["executionId"]="invalid"; negative("CallbackEvent",bad)
summary=doc["paths"]["/api/workbench/v1/job/list"]["post"]["responses"]["200"]["content"]["application/json"]["examples"]["success"]["value"]["data"]["items"][0]
bad=copy.deepcopy(summary); bad["availableViews"]=["iso"]; negative("JobSummary",bad)
bad=copy.deepcopy(summary); bad["availableViews"]=["front","back","left","right","top","bottom"]; negative("JobSummary",bad)
bad=copy.deepcopy(summary); bad.pop("availableViews"); negative("JobSummary",bad)
ack={k:success[k] for k in ("requestId","dispatchId","executionId","event")}; ack.update(applied=True,state="running"); negative("CallbackAck",ack)
ack.update(applied=False,state="succeeded"); negative("CallbackAck",ack)
# Verify private routes are never exposed as browser-bearer routes.
security=doc["components"]["securitySchemes"]
assert security["ImageApiKey"]["type"] == "apiKey" and security["ImageApiKey"]["in"] == "header" and security["ImageApiKey"]["name"] == "X-API-Key"
assert security["ImageBrowserApiKey"]["type"]=="apiKey" and security["ImageBrowserApiKey"]["in"]=="header" and security["ImageBrowserApiKey"]["name"]=="X-API-Key"
for route,methods in doc["paths"].items():
    op=methods["post"]
    expected="ImageBrowserApiKey" if route.startswith(("/api/image2cad/v1/image/","/api/image2cad/v1/video/")) else ("ImageApiKey" if route.startswith("/api/image2cad/v1/reconstruction/") or route=="/api/workbench/v1/internal/job-callback" else "WorkshopBearer")
    assert op["security"] == [{expected:[]}],route
cb=doc["paths"]["/api/workbench/v1/internal/job-callback"]["post"]
source=[param for param in cb["parameters"] if param["name"]=="X-Provider-Source"]
assert len(source)==1 and source[0]["in"]=="header" and source[0]["required"] is True and source[0]["schema"]["const"]=="image_video"
assert "403" in cb["responses"]
print(f"PASS: {len(doc['paths'])} POST paths, {len(schemas)} schemas, {count} request/response examples, 11 negative schema cases; exact claim digest and 9 distinct object keys verified.")
