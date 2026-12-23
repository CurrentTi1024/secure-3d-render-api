from __future__ import annotations
import copy
import json
from pathlib import Path
from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

doc=json.loads((Path(__file__).resolve().parents[1]/"docs/v2.4/Render_Service_API_v2.4.openapi.json").read_text(encoding="utf-8"))
base="urn:workshop:render:v2.4"
registry=Registry().with_resource(base,Resource.from_contents(doc,default_specification=DRAFT202012))
def v(schema):
    root={"$schema":"https://json-schema.org/draft/2020-12/schema","$id":base,"components":doc["components"],**schema}
    Draft202012Validator.check_schema(root)
    return Draft202012Validator(root,registry=registry,format_checker=FormatChecker())
for schema in doc["components"]["schemas"].values():
    Draft202012Validator.check_schema(schema)
paths=doc["paths"]
assert sum("post" in p for p in paths.values())==12 and {k for k,p in paths.items() if "get" in p}=={"/health"}
count=0;opts_count=0
for p,methods in paths.items():
    for op in methods.values():
        for section in [op.get("requestBody",{}),*op["responses"].values()]:
            for mime,c in section.get("content",{}).items():
                if "schema" not in c: continue
                schema=c["schema"]
                validator=v(schema)
                for ex in ([c["example"]] if "example" in c else [])+[x["value"] for x in c.get("examples",{}).values() if "value" in x]:
                    assert validator.is_valid(ex),(p,mime,[e.message for e in validator.iter_errors(ex)])
                    count+=1
                    if mime=="multipart/form-data" and isinstance(ex,dict) and "options" in ex:
                        opts_schema=schema["properties"]["options"]["contentSchema"]
                        v(opts_schema).validate(json.loads(ex["options"]))
                        opts_count+=1
def reject(name,value):
    assert not v({"$ref":"#/components/schemas/"+name}).is_valid(value), name
frame=json.loads(paths["/api/v1/render/frame"]["post"]["requestBody"]["content"]["multipart/form-data"]["example"]["options"])
reject("FrameOptions",{**frame,"points":[[0.2,0.2]]})
reject("FrameOptions",{**frame,"view":"orbit"})
reject("FrameOptions",{**frame,"span":100})
reject("FrameOptions",{**frame,"nodes":[]})
reject("ExportOptions",{**frame})
reject("ResizeOptions",{"dimensions":[0,1,1]})
reject("RenderFrameResult",{"distance":-1})
reject("EditorPick",{"frameSeq":2,"hit":{"instanceId":"a"}})
reject("EditorMeasure",{"frameSeq":2,"calibrated":True,"distanceMm":-1})
reject("EditorSave",{"kind":"single","requestId":"2b4fa203-7c0d-41b5-861a-14e9ba5a7780","scene":{"instances":[]}})
reject("PreviewSeven",{"views":{"front":"iVBORw0KGgo1234"}})
reject("EditorFrame",{"frameSeq":-1,"scene":{"instances":[]}})
print(f"PASS: 12 POST + private health GET, {len(doc['components']['schemas'])} schemas, {count} request/response examples and {opts_count} nested multipart JSON examples, 12 negative cases.")
