from __future__ import annotations
import copy
import json
from pathlib import Path
from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

doc=json.loads((Path(__file__).resolve().parents[1]/"docs/v2.4/Workshop_Platform_API_v2.4.openapi.json").read_text(encoding="utf-8"))
base="urn:workshop:platform:v2.4"
registry=Registry().with_resource(base,Resource.from_contents(doc,default_specification=DRAFT202012))
def v(schema):
    root={"$schema":"https://json-schema.org/draft/2020-12/schema","$id":base,"components":doc["components"],**schema}
    Draft202012Validator.check_schema(root)
    return Draft202012Validator(root,registry=registry,format_checker=FormatChecker())
for schema in doc["components"]["schemas"].values():
    Draft202012Validator.check_schema(schema)
paths=doc["paths"]
assert sum("post" in p for p in paths.values())==22 and {k for k,p in paths.items() if "get" in p}=={"/health/live","/health/ready"}
count=0
for path,methods in paths.items():
    op=next(iter(methods.values()))
    for section in [op.get("requestBody",{}),*op["responses"].values()]:
        for mime,c in section.get("content",{}).items():
            if "schema" not in c:continue
            validator=v(c["schema"])
            for ex in ([c["example"]] if "example" in c else [])+[x["value"] for x in c.get("examples",{}).values() if "value" in x]:
                assert validator.is_valid(ex),(path,mime,[e.message for e in validator.iter_errors(ex)])
                count+=1
negative_count=0
def invalid(name,val):
    global negative_count
    assert not v({"$ref":"#/components/schemas/"+name}).is_valid(val),name
    negative_count+=1
id="d16091e1-d7f9-4a12-b23d-10fe265fdab0";rid="2b4fa203-7c0d-41b5-861a-14e9ba5a7780"
invalid("AssetList",{"scope":"single","includeUnlisted":True})
invalid("AssetList",{"scope":"assembly","vendorIds":[id]})
invalid("AssetList",{"scope":"library","pageSize":99})
invalid("AssetAddress",{"assetId":id,"includeUnlisted":True})
invalid("Preview",{"assetId":id,"expectedRevision":-1,"view":"front"})
invalid("Preview",{"assetId":id,"expectedRevision":1,"view":"fake"})
invalid("ConfigQuery",{"group":"Bad/Path"})
invalid("ConfigUpsert",{"id":id,"group":"vendor","displayName":"Test","requestId":rid})
invalid("ConfigUpsert",{"group":"vendor","displayName":"Test","requestId":rid,"expectedRevision":1})
invalid("RuntimeUpdate",{"scope":"text","changes":{},"expectedRevision":1,"requestId":rid})
invalid("RuntimeUpdate",{"scope":"text","changes":{"maxStarts":1001},"expectedRevision":1,"requestId":rid})
invalid("LibraryVisibilityResult",{"id":id,"revision":1,"visible":False,"status":"published","ready":True})
invalid("AssetImport",{"file":"@a.glb","name":"x","kind":"single","requestId":rid,"mediaSha256":"wrong"})
invalid("LibraryReference",{"assetId":id,"referenceUrl":"javascript:alert(1)","expectedRevision":1,"requestId":rid})
invalid("LibraryUpdate",{"assetId":id,"expectedRevision":1,"requestId":rid,"name":"x","vendorId":id,"categoryId":id})
invalid("LibraryDelete",{"assetId":id,"expectedRevision":1,"requestId":rid,"deleteFiles":True})
invalid("LibraryDeleteResult",{"id":id,"revision":1,"deleted":False})
invalid("Option",{"id":id,"slug":"arm","displayName":"Arm"})
invalid("Option",{"id":id,"slug":"arm","displayName":"Arm","count":-1})
invalid("TeamReadOnlyRequest",{"id":id,"expectedUpdateTime":"2026-12-27T10:00:00Z","readOnly":True})
invalid("TeamReadOnlyRequest",{"id":id,"expectedUpdateTime":True,"expectedReadOnly":False,"readOnly":True})
invalid("TeamReadOnlyRequest",{"id":id,"expectedUpdateTime":"2026-12-27T10:00:00Z","expectedReadOnly":False,"readOnly":True,"memberNt":[]})
for route,methods in paths.items():
    assert next(iter(methods.values()))["security"]==([] if route.startswith("/health/") else [{"WorkshopBearer":[]}]),route
print(f"PASS: 22 POST + 2 private GET, {len(doc['components']['schemas'])} schemas, {count} method examples, {negative_count} negative schema cases.")
