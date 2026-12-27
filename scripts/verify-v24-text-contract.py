from __future__ import annotations
import copy
import hashlib
import json
from pathlib import Path
from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

path=Path(__file__).resolve().parents[1]/"docs/v2.4/Text2CAD_API_v2.4.openapi.json"
doc=json.loads(path.read_text(encoding="utf-8"))
base="urn:workshop:text2cad:v2.4"
registry=Registry().with_resource(base,Resource.from_contents(doc,default_specification=DRAFT202012))
def validator(schema):
    root={"$schema":"https://json-schema.org/draft/2020-12/schema","$id":base,"components":doc["components"],**schema}
    Draft202012Validator.check_schema(root)
    return Draft202012Validator(root,registry=registry,format_checker=FormatChecker())
schemas=doc["components"]["schemas"]
for schema in schemas.values():
    Draft202012Validator.check_schema(schema)
count=0
for path,methods in doc["paths"].items():
    assert set(methods)=={"post"}
    op=methods["post"]
    for section in [op.get("requestBody",{}),*op["responses"].values()]:
        for mime,c in section.get("content",{}).items():
            if "schema" not in c:continue
            v=validator(c["schema"])
            for ex in ([c["example"]] if "example" in c else [])+[x["value"] for x in c.get("examples",{}).values() if "value" in x]:
                assert v.is_valid(ex),(path,mime,[x.message for x in v.iter_errors(ex)])
                count+=1
assert len(doc["paths"])==9
execute=doc["paths"]["/api/text2cad/v1/generation/execute"]["post"]["requestBody"]["content"]["application/json"]["example"]
callback=doc["paths"]["/api/workbench/v1/internal/job-callback"]["post"]["requestBody"]["content"]["application/json"]["examples"]
canon={k:v for k,v in execute.items() if k!="dispatchId"}
assert hashlib.sha256(json.dumps(canon,sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False).encode("utf-8")).hexdigest()==callback["claim"]["value"]["requestSha256"]
assert len(set([execute["output"]["modelKey"],execute["output"]["receiptKey"],*execute["output"]["views"].values()]))==9
def invalid(name,value):
    assert not validator({"$ref":"#/components/schemas/"+name}).is_valid(value),name
v=validator({"$ref":"#/components/schemas/TextCreateRequest"})
create=doc["paths"]["/api/workbench/v1/job/text-create"]["post"]["requestBody"]["content"]["application/json"]["example"]
for content in ("中文\n和\t日本語","🤖e\u0301\r\n\t","x"*32000):
    assert v.is_valid({**create,"messages":[{"role":"user","content":content}]})
for content in ("","x"*32001,"bad\x00","bad\x7f", "bad\ud800"):
    invalid("TextCreateRequest",{**create,"messages":[{"role":"user","content":content}]})
invalid("TextCreateRequest",{**create,"prompt":"old one-shot"})
invalid("TextCreateRequest",{**create,"options":{"format":"urdf"}})
invalid("TextCreateRequest",{**create,"passed":True})
invalid("TextCreateRequest",{**create,"messages":[]})
invalid("TextCreateRequest",{**create,"messages":[{"role":"assistant","content":"bad first role"}]})
invalid("TextCreateRequest",{**create,"messages":[{"role":"system","content":"bad role"}]})
invalid("TextCreateRequest",{**create,"messages":[{"role":"user","content":"x"}]*130})
single={"stage":"question","passed":False,"feedback":"### 請問？\n\n```single\nA. 12 吋\nB. 8 吋\n```"}
multi={"stage":"question","passed":False,"feedback":"### 請選擇\n\n```multi\nA. 柔性\nB. 可調整\n```"}
confirm={"stage":"confirm","passed":False,"feedback":"## 建模規格\n- 柔性接觸面"}
passed={"stage":"passed","passed":True,"feedback":""}
for ex in (single,multi,confirm,passed):
    assert validator({"$ref":"#/components/schemas/PromptCheckResult"}).is_valid(ex)
for ex in (single,multi,confirm):
    assert validator({"$ref":"#/components/schemas/TextCreateResult"}).is_valid(ex)
job={"jobId":"J001","attemptNo":1,"phase":"queued"}
assert validator({"$ref":"#/components/schemas/TextCreateResult"}).is_valid({**passed,"job":job})
for ex in ({"passed":True,"feedback":[]},{**passed,"feedback":"bad"},{**passed,"passed":False},{**confirm,"passed":True},{**single,"feedback":""},{**single,"feedback":["old array"]},{**single,"feedback":"x"*32001},{**single,"stage":"done"},{**single,"job":job}):
    invalid("PromptCheckResult",ex)
invalid("TextCreateResult",passed)
invalid("TextCreateResult",{**confirm,"job":job})
invalid("PromptCheckRequest",{"requestId":create["requestId"],"prompt":"old one-shot"})
invalid("PromptCheckRequest",{"requestId":create["requestId"],"messages":create["messages"],"conversationId":create["conversationId"]})
invalid("TextExecuteRequest",{**execute,"sourceType":"image"})
bad=copy.deepcopy(callback["succeeded"]["value"]);bad["files"].pop();invalid("CallbackEvent",bad)
bad=copy.deepcopy(callback["succeeded"]["value"]);bad["files"][1]["contentType"]="model/gltf-binary";invalid("CallbackEvent",bad)
bad=copy.deepcopy(callback["succeeded"]["value"]);bad["files"][1]["bytes"]=9*1024*1024;invalid("CallbackEvent",bad)
bad=copy.deepcopy(callback["succeeded"]["value"]);bad["files"][2]=copy.deepcopy(bad["files"][1]);invalid("CallbackEvent",bad)
bad=copy.deepcopy(callback["claim"]["value"]);bad.pop("dispatchId");invalid("CallbackEvent",bad)
# Verify private routes are never exposed as browser-bearer routes.
security=doc["components"]["securitySchemes"]
assert security["TextApiKey"]["type"] == "apiKey" and security["TextApiKey"]["in"] == "header" and security["TextApiKey"]["name"] == "X-API-Key"
for route,methods in doc["paths"].items():
    op=methods["post"]
    expected="TextApiKey" if (route.startswith("/api/text2cad/v1/generation/") or route=="/api/workbench/v1/internal/job-callback") else "WorkshopBearer"
    assert op["security"] == [{expected:[]}],route
cb=doc["paths"]["/api/workbench/v1/internal/job-callback"]["post"]
source=[param for param in cb["parameters"] if param["name"]=="X-Provider-Source"]
assert len(source)==1 and source[0]["in"]=="header" and source[0]["required"] is True and source[0]["schema"]["const"]=="text"
assert "403" in cb["responses"]
print(f"PASS: {len(doc['paths'])} POST, {len(schemas)} schemas, {count} examples; Multi-turn invalid payloads, Unicode checksum, 9 distinct keys, Unicode/32000 boundary, strict stage combinations and final receipt.")
