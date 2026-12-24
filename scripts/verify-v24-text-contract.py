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
execute=doc["paths"]["/api/v1/generation/execute"]["post"]["requestBody"]["content"]["application/json"]["example"]
callback=doc["paths"]["/api/v1/job/callback"]["post"]["requestBody"]["content"]["application/json"]["examples"]
canon={k:v for k,v in execute.items() if k!="dispatchId"}
assert hashlib.sha256(json.dumps(canon,sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False).encode("utf-8")).hexdigest()==callback["claim"]["value"]["requestSha256"]
assert len(set([execute["output"]["modelKey"],execute["output"]["receiptKey"],*execute["output"]["views"].values()]))==9
def invalid(name,value):
    assert not validator({"$ref":"#/components/schemas/"+name}).is_valid(value),name
v=validator({"$ref":"#/components/schemas/TextCreateRequest"})
create=doc["paths"]["/api/v1/job/text-create"]["post"]["requestBody"]["content"]["application/json"]["example"]
for prompt in ("中文\n和\t日本語","🤖e\u0301\r\n\t","x"*32000):
    assert v.is_valid({**create,"prompt":prompt})
for prompt in ("","x"*32001,"bad\x00","bad\x7f", "bad\ud800"):
    invalid("TextCreateRequest",{**create,"prompt":prompt})
invalid("TextCreateRequest",{**create,"options":{"format":"stl"}})
invalid("TextCreateRequest",{**create,"options":{"format":"urdf"}})
invalid("TextCreateRequest",{**create,"passed":True})
invalid("PromptCheckResult",{"passed":True,"feedback":["contradiction"]})
invalid("PromptCheckResult",{"passed":False,"feedback":[]})
invalid("PromptCheckResult",{"passed":False,"feedback":["x"*513]})
invalid("PromptNeedsRevision",{"passed":False,"feedback":["fix"],"jobId":"J001"})
invalid("TextExecuteRequest",{**execute,"sourceType":"image"})
bad=copy.deepcopy(callback["succeeded"]["value"]);bad["files"].pop();invalid("CallbackEvent",bad)
bad=copy.deepcopy(callback["succeeded"]["value"]);bad["files"][1]["contentType"]="model/gltf-binary";invalid("CallbackEvent",bad)
bad=copy.deepcopy(callback["succeeded"]["value"]);bad["files"][1]["bytes"]=9*1024*1024;invalid("CallbackEvent",bad)
bad=copy.deepcopy(callback["succeeded"]["value"]);bad["files"][2]=copy.deepcopy(bad["files"][1]);invalid("CallbackEvent",bad)
bad=copy.deepcopy(callback["claim"]["value"]);bad.pop("dispatchId");invalid("CallbackEvent",bad)
print(f"PASS: {len(doc['paths'])} POST, {len(schemas)} schemas, {count} examples; 18 invalid payloads, Unicode checksum, 9 distinct keys, Unicode/32000 boundary.")
