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
assert sum("post" in p for p in paths.values())==13 and {k for k,p in paths.items() if "get" in p}=={"/health","/health/live","/health/ready"}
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
negative_count=0
positive_count=0
def reject(name,value):
    global negative_count
    assert not v({"$ref":"#/components/schemas/"+name}).is_valid(value), name
    negative_count+=1
def accept(name,value):
    global positive_count
    assert v({"$ref":"#/components/schemas/"+name}).is_valid(value), name
    positive_count+=1
frame=json.loads(paths["/api/render/v1/frame"]["post"]["requestBody"]["content"]["multipart/form-data"]["example"]["options"])
reject("FrameOptions",{**frame,"points":[[0.2,0.2]]})
reject("FrameOptions",{**frame,"view":"orbit"})
reject("FrameOptions",{**frame,"span":100})
reject("FrameOptions",{**frame,"nodes":[]})
nodes24=[{**frame["nodes"][0],"id":f"model{i}"} for i in range(24)]
accept("FrameOptions",{**frame,"nodes":nodes24})
reject("FrameOptions",{**frame,"nodes":[*nodes24,{**nodes24[0],"id":"extra"}]})
for route in ("frame","preview-six","preview-views","export"):
    schema=paths["/api/render/v1/"+route]["post"]["requestBody"]["content"]["multipart/form-data"]["schema"]
    assert schema["maxProperties"] == 25
reject("ExportOptions",{**frame})
lod_meta={"sourceSha256":"a"*64,"algorithmVersion":"workbench-static-lod-v1",
          "sourceFaces":125000,"sourceBoundsM":[[-.5,0.,-.5],[.5,1.,.5]],
          "sourceAnchorM":[0.,0.,0.],"sourceDimensionsMm":[1000.,1000.,1000.],
          "sourceCornersM":[[x,y,z] for x in (-.5,.5) for y in (0.,1.) for z in (-.5,.5)],
          "proxyFaces":100000,"proxySha256":"b"*64}
accept("LodBuildOptions",{"sourceSha256":"a"*64})
reject("LodBuildOptions",{"sourceSha256":"a"*64,"target":10000})
accept("DisplayLodDescriptor",lod_meta)
reject("DisplayLodDescriptor",{**lod_meta,"proxyFaces":250001})
alias=frame["nodes"][0]["asset"]
dopts={**frame,"interactionProxy":True,"points":[],"displayLods":{alias:lod_meta}}
accept("FrameOptions",dopts)
reject("FrameOptions",{**dopts,"interactionProxy":False})
reject("FrameOptions",{**dopts,"points":[[.1,.1]],"span":100,"center":[0,0,0]})
reject("ExportOptions",{"nodes":frame["nodes"],"displayLods":{alias:lod_meta}})

reject("ResizeOptions",{"dimensions":[0,1,1]})
reject("RenderFrameResult",{"distance":-1})
reject("EditorPick",{"frameSeq":2,"hit":{"instanceId":"a"}})
reject("EditorMeasure",{"frameSeq":2,"calibrated":True,"distanceMm":-1})
reject("EditorSave",{"kind":"single","requestId":"2b4fa203-7c0d-41b5-861a-14e9ba5a7780","scene":{"instances":[]}})
reject("PreviewSeven",{"views":{"front":"iVBORw0KGgo1234"}})
reject("EditorFrame",{"frameSeq":-1,"scene":{"instances":[]}})
node=copy.deepcopy(frame["nodes"][0])
node["linkId"]="腕.軸:1"
node["parentId"]="root"
accept("RenderNode",node)
reject("RenderNode",{**node,"linkId":"bad\u0000"})
legacy={"nodes":frame["nodes"],"points":[],"view":"front","selected":""}
accept("LegacyPreviewSixOptions",legacy)
reject("LegacyPreviewSixOptions",{**legacy,"points":[[0.1,0.1]]})
reject("LegacyPreviewSixOptions",{**legacy,"view":"orbit"})
reject("LegacyPreviewSixOptions",{**legacy,"span":100})
reject("PreviewOptions",legacy)
public=copy.deepcopy(paths["/api/workbench/v1/editor/frame"]["post"]["requestBody"]["content"]["application/json"]["example"])
accept("EditorFrame",{**public,"exactDisplay":True})
reject("EditorFrame",{**public,"exactDisplay":True,"points":[[0.1,0.1]]})
reject("EditorFrame",{**public,"draftId":"d16091e1-d7f9-4a12-b23d-10fe265fdab0","draftRevision":None})
reject("EditorFrame",{**public,"draftRevision":1})
reject("EditorFrame",{**public,"spanMm":0.001})
accept("EditorFrame",{**public,"spanMm":10000000,"centerMm":[-10000000,0,10000000]})
reject("EditorFrame",{**public,"spanMm":10000001})
source={"id":"d16091e1-d7f9-4a12-b23d-10fe265fdab0","revision":1,"name":"","kind":"single","source":"upload","format":"7z","calibrated":True,"locked":False,"editable":True,"links":["基座.1"],"controls":[],"jointPreset":{}}
accept("SourceMeta",source)
reject("SourceMeta",{**source,"format":"assembly"})
security=doc["components"]["securitySchemes"]
assert "RenderBearer" not in security
assert security["RenderApiKey"]["type"]=="apiKey" and security["RenderApiKey"]["name"]=="X-API-Key" and security["RenderApiKey"]["in"]=="header"
for route,methods in paths.items():
    if route in {"/health","/health/live","/health/ready"}:
        assert methods["get"]["security"]==[]
    else:
        expected="RenderApiKey" if route.startswith("/api/render/v1/") else "WorkshopBearer"
        assert methods["post"]["security"]==[{expected:[]}],route
print(f"PASS: 13 POST + 3 private health GET, {len(doc['components']['schemas'])} schemas, {count} request/response examples and {opts_count} nested multipart JSON examples, {negative_count} negative and {positive_count} additional positive cases.")
