from __future__ import annotations
import base64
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
assert len(doc["paths"])==13
# Keep descriptions aligned with the current Markdown execution contract, not
# the historical 1/2/4-second backoff or indefinite permit retention.
info = doc["info"]["description"]
assert "fixed deadline and final 60s reconciliation grace" in info
assert "releases only its logical permit" in info
assert "Only verified callbacks or terminal receipt can release" not in info
for interactive_route in (
    "/api/image2cad/v1/image/segment",
    "/api/image2cad/v1/video/segment",
    "/api/image2cad/v1/video/propagate",
    "/api/image2cad/v1/video/preview",
):
    description = doc["paths"][interactive_route]["post"]["description"]
    assert "10/20/30" in description and "0–250ms jitter" in description
    assert "IMAGE_CAD_INTERACTIVE_RETRY_BASE_SECONDS" in description
    assert "1/2/4" not in description
negative_count=0
def negative(schema_name, val):
    global negative_count
    v=validator({"$ref":"#/components/schemas/"+schema_name})
    assert not v.is_valid(val), schema_name
    negative_count+=1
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
multi=doc["paths"]["/api/workbench/v1/job/create"]["post"]["requestBody"]["content"]["multipart/form-data"]["examples"]["multi"]["value"]
assert validator({"$ref":"#/components/schemas/GenerateRequest"}).is_valid(multi)
negative("GenerateRequest",{**multi,"mediaSha256":"a"*64})
negative("GenerateRequest",{**multi,"file":multi["file"][:1]})
negative("GenerateRequest",{**multi,"file":multi["file"][0]})
negative("GenerateRequest",{**multi,"selection":{"views":multi["selection"]["views"][:1]}})
negative("GenerateRequest",{**multi,"selection":{"views":[{**multi["selection"]["views"][0],"fileName":"000.jpg"},multi["selection"]["views"][1]]}})
negative("GenerateRequest",{**multi,"selection":{"views":[multi["selection"]["views"][0],multi["selection"]["views"][0]]}})
counted = [{**multi["selection"]["views"][0], "mediaSha256": f"{n:064x}"} for n in range(17)]
assert validator({"$ref":"#/components/schemas/GenerateRequest"}).is_valid({
    **multi, "selection":{"views":counted[:16]}, "file":multi["file"]*8
})
negative("GenerateRequest",{**multi,"file":multi["file"]*9})
negative("GenerateRequest",{**multi,"selection":{"views":counted},"file":multi["file"]*8})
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
    assert op["security"] == [{expected:[], **({"VideoOwnerBearer": []} if route.startswith("/api/image2cad/v1/video/") else {})}],route
cb=doc["paths"]["/api/workbench/v1/internal/job-callback"]["post"]
source=[param for param in cb["parameters"] if param["name"]=="X-Provider-Source"]
assert len(source)==1 and source[0]["in"]=="header" and source[0]["required"] is True and source[0]["schema"]["const"]=="image_video"
assert "403" in cb["responses"]
video_prefix="/api/image2cad/v1/video/"
vsegment=doc["paths"][video_prefix+"segment"]["post"]["requestBody"]["content"]["application/json"]["example"]
vprop=doc["paths"][video_prefix+"propagate"]["post"]["requestBody"]["content"]["application/json"]["example"]
vpreview=doc["paths"][video_prefix+"preview"]["post"]["requestBody"]["content"]["application/json"]["example"]
assert set(vsegment)=={"videoId","frameIndex","prompts"}
assert set(vprop)=={"videoId","requestId","prompts"}
assert set(vpreview)=={"videoId","propagationId"}
negative("VideoSegmentRequest",{**vsegment,"requestId":vprop["requestId"]})
negative("VideoSegmentRequest",{**vsegment,"objectId":"O1","expectedRevision":0})
negative("VideoSegmentRequest",{**vsegment,"prompts":[]})
negative("VideoSegmentRequest",{**vsegment,"prompts":[{"frameIndex":0,"points":[{"x":.5,"y":.5,"positive":False}]}]})
negative("PropagateRequest",{**vprop,"revision":1})
negative("VideoPreviewRequest",{**vpreview,"propagationId":"not-a-v4-uuid"})
negative("VideoPreviewRequest",{**vpreview,"count":1})
assert video_prefix+"masks" not in doc["paths"] and video_prefix+"close" not in doc["paths"]
assert doc["paths"][video_prefix+"preview"]["post"]["responses"]["200"]["content"]["video/mp4"]["schema"]["format"]=="binary"
selection=doc["paths"][video_prefix+"propagate"]["post"]["responses"]["200"]["content"]["application/json"]["examples"]["success"]["value"]["data"]
frozen={"propagationId":selection["propagationId"],"width":2,"height":2,"frameCount":selection["frameCount"],
        "views":[{"frameIndex":v["frameIndex"],"ptsUs":v["ptsUs"],"maskBase64":v["maskBase64"],
                  "mediaSha256":hashlib.sha256(base64.b64decode(v["imageBase64"],validate=True)).hexdigest()} for v in selection["selected"]]}
assert all(v["imageContentType"] in {"image/png","image/jpeg"} for v in selection["selected"])
assert all(len(base64.b64decode(v["imageBase64"],validate=True))<=2097152 for v in selection["selected"])
negative("Propagation",{**selection,"selected":[{k:x for k,x in v.items() if k!="imageBase64"} for v in selection["selected"]]})
video_form=doc["paths"]["/api/workbench/v1/job/create"]["post"]["requestBody"]["content"]["multipart/form-data"]["examples"]["video"]["value"]
assert video_form["selection"]==frozen
assert validator({"$ref":"#/components/schemas/VideoGenerateRequest"}).is_valid(video_form)
negative("VideoGenerateRequest",{**video_form,"file":video_form["file"][:-1]})
negative("VideoGenerateRequest",{**video_form,"mediaSha256":"a"*64})
negative("VideoGenerateRequest",{**video_form,"file":"original.mp4"})
negative("VideoSelection",{**frozen,"views":frozen["views"][:-1]})
assert validator({"$ref":"#/components/schemas/VideoSelection"}).is_valid(frozen)
negative("VideoSelection",{**frozen,"objectId":"O1","revision":1})
negative("VideoSelection",{**frozen,"propagationId":"invalid"})
platform=json.loads(doc_path.with_name("Workshop_Platform_API_v2.4.openapi.json").read_text())
platform_selection=copy.deepcopy(platform["components"]["schemas"]["Job_VideoSelection"])
platform_selection["properties"]["views"]["items"]["$ref"]="#/components/schemas/VideoFrameSelection"
assert platform_selection==schemas["VideoSelection"]
def semantic_schema(value):
    if isinstance(value, dict):
        return {k: semantic_schema(v) for k, v in value.items() if k != "description"}
    if isinstance(value, list):
        return [semantic_schema(v) for v in value]
    if isinstance(value, str):
        return value.replace("#/components/schemas/Job_", "#/components/schemas/")
    return value
for schema_name in ("MultiImageView", "MultiImageSelection", "MultiImageGenerateRequest", "VideoFrameSelection", "VideoSelection", "VideoGenerateRequest", "GenerateRequest"):
    assert semantic_schema(platform["components"]["schemas"]["Job_"+schema_name]) == semantic_schema(schemas[schema_name]), schema_name
assert schemas["ImageSegmentRequest"]["properties"]["file"]["x-maxBytes"] == 20000000
assert schemas["ImageGenerateRequest"]["properties"]["file"]["x-maxBytes"] == 20000000
assert schemas["ImageGenerateRequest"]["properties"]["file"]["x-defaultPolicyMaxBytes"] == 10000000
multi_file = schemas["MultiImageGenerateRequest"]["properties"]["file"]
assert multi_file["items"]["x-maxBytes"] == 20000000 and multi_file["x-maxTotalBytes"] == 104857600
assert multi_file["x-defaultPolicyMaxTotalBytes"] == 104857600
assert multi_file["maxItems"] == schemas["MultiImageSelection"]["properties"]["views"]["maxItems"] == 16
context = platform["components"]["schemas"]["AccessContext"]
assert context["properties"]["features"]["properties"]["multiImageMaxImages"]["maximum"] == 16
limits = context["properties"]["features"]["properties"]["multiImageMaxBytes"]
assert (limits["minimum"],limits["maximum"]) == (2000000,104857600)
media = context["properties"]["mediaLimits"]
assert "mediaLimits" in context["required"]
assert (media["properties"]["imageMaxBytes"]["minimum"],media["properties"]["imageMaxBytes"]["maximum"]) == (1000000,20000000)
assert (media["properties"]["videoMaxBytes"]["minimum"],media["properties"]["videoMaxBytes"]["maximum"]) == (1000000,200000000)
assert "videoMaxSeconds" in media["required"] and (media["properties"]["videoMaxSeconds"]["minimum"],media["properties"]["videoMaxSeconds"]["maximum"]) == (1,180)
assert schemas["VideoUploadRequest"]["properties"]["file"]["x-maxSeconds"] == 180
assert schemas["VideoGenerateRequest"]["properties"]["file"]["items"]["x-maxBytes"] == 2097152
assert schemas["VideoGenerateRequest"]["properties"]["file"]["x-maxTotalBytes"] == 33554432
# Interactive BUSY is a strict, unique, opt-in business response. Ordinary errors remain ordinary.
interactive_busy={"code":429,"message":"Image2CAD busy.","data":None}
interactive_routes={"/api/image2cad/v1/"+r for r in ("image/segment","video/segment","video/propagate","video/preview")}
assert validator({"$ref":"#/components/schemas/InteractiveMaskBusy"}).is_valid(interactive_busy)
negative("InteractiveMaskBusy",{**interactive_busy,"code":503})
negative("InteractiveMaskBusy",{**interactive_busy,"message":"Other warning"})
negative("InteractiveMaskBusy",{**interactive_busy,"data":{}})
negative("InteractiveMaskBusy",{**interactive_busy,"retryAfter":1})
for route,methods in doc["paths"].items():
    response=methods["post"]["responses"]["200"]["content"].get("application/json",{})
    if route in interactive_routes:
        assert response["examples"]["busy"]["value"]==interactive_busy,route
        assert validator(response["schema"]).is_valid(interactive_busy),route
        assert validator(response["schema"]).is_valid({"code":429,"message":"Quota exceeded.","data":None}),route
    else:
        assert "busy" not in response.get("examples",{}) or route.endswith("/reconstruction/execute"),route
print(f"PASS: {len(doc['paths'])} POST paths, {len(schemas)} schemas, {count} request/response examples, {negative_count} negative schema cases; four exact interactive BUSY envelopes; stateless video and matching platform selection schema; exact claim digest and 9 distinct object keys verified.")
