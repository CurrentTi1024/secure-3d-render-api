"""Receipt-adapter compatibility regression (not a current design contract). No network or production services.
Run: python scripts/verify-receipt-compat-contract.py
Dependencies: jsonschema, pillow.
"""
from pathlib import Path
from copy import deepcopy as copy
from jsonschema import Draft202012Validator, FormatChecker, ValidationError
import json,sys,base64,io,hashlib,struct,unicodedata
from PIL import Image
root=Path(__file__).parent
spec=json.loads(Path(sys.argv[1] if len(sys.argv)>1 else root.parent/"tests/fixtures/receipt-adapter-contract.openapi.json").read_text(encoding="utf-8"))
S=spec["components"]["schemas"]
F=FormatChecker()
def check(schema,data):
    Draft202012Validator({**schema,"components":spec["components"]},format_checker=F).validate(data)
def validate(name,data):check({"$ref":"#/components/schemas/"+name},data)
def endpoint(path):return spec["paths"][(("/api/image2cad/v1/" if path.startswith(("image/","video/","reconstruction/")) else "/api/workbench/v1/")+path)]["post"]
def req(path):
    d=next(iter(endpoint(path)["requestBody"]["content"].values()))
    return copy(d["example"])
def resp(path):
    return copy(endpoint(path)["responses"]["200"]["content"]["application/json"]["examples"]["success"]["value"]["data"])
results=[]
def record(name,fn,should_reject=False):
    try:fn()
    except (ValidationError,ValueError,AssertionError,KeyError,TypeError) as e:
        if not should_reject: raise
        results.append((name,"REJECTED as expected"))
    else:
        if should_reject:raise AssertionError("Unexpected pass: "+name)
        results.append((name,"PASS"))
def change(d,**kv):return {**copy(d),**kv}
def omit(d,k):d=copy(d);d.pop(k,None);return d
def mask_raw(b64,width,height,nonempty=True):
    raw=base64.b64decode(b64,validate=True)
    if len(raw)>2*1024*1024:raise ValueError("mask size")
    with Image.open(io.BytesIO(raw)) as im:
        if im.format!="PNG" or im.mode!="L" or im.size!=(width,height) or width*height>16_777_216:raise ValueError("mask metadata")
        im.verify()
    with Image.open(io.BytesIO(raw)) as im:
        im.load()
        pixels=im.histogram()
        if sum(pixels[1:255]) or (nonempty and not pixels[255]):raise ValueError("mask binary/empty")
    return raw
def frames(items,frame_count,width,height,pts_map=None):
    previous=(-1,-1)
    for v in items:
        idx,pts=v["frameIndex"],v["ptsUs"]
        if not (previous[0]<idx<frame_count and previous[1]<pts):raise ValueError("not strictly increasing")
        if pts_map is not None and pts_map[idx]!=pts:raise ValueError("pts differs from decode")
        mask_raw(v["maskBase64"],width,height)
        previous=(idx,pts)
def session(d):
    validate("VideoSession",d)
    pts=d["framePtsUs"]
    if d["width"]*d["height"]>16_777_216 or d["width"]*d["height"]*d["frameCount"]>12_000_000_000:raise ValueError("decoded pixel budget")
    if len(pts)!=d["frameCount"] or pts[0]!=0 or any(b<=a for a,b in zip(pts,pts[1:])) or pts[-1]>=d["durationUs"]:raise ValueError("invalid decoded timeline")
def propagate(d,width=2,height=2):
    validate("Propagation",d)
    if d["validFrameCount"]>d["frameCount"]:raise ValueError("validFrameCount > frameCount")
    if d["canGenerate"]:frames(d["selected"],d["frameCount"],width,height)
def create(d,media=None,pts_map=None):
    validate("GenerateRequest",d)
    if media is not None and hashlib.sha256(media).hexdigest()!=d["mediaSha256"]:raise ValueError("media digest differs")
    sel=d["selection"]
    if d["sourceType"]=="image":mask_raw(sel["maskBase64"],sel["width"],sel["height"])
    else:frames(sel["masks"],sel["frameCount"],sel["width"],sel["height"],pts_map)
def outputs(r):
    validate("ReconstructRequest",r)
    inp=r["input"];out=r["output"];keys=[out["modelKey"],*out["views"].values()]
    if len(set(keys))!=7 or any(k.startswith("/") or any(p in ("",".","..") for p in k.split("/")) for k in keys):raise ValueError("invalid keys")
    if inp["mediaKey"]==inp["selectionKey"]:raise ValueError("input aliases")
    if inp["bucket"]==out["bucket"] and set(keys)&{inp["mediaKey"],inp["selectionKey"]}:raise ValueError("input overwrite")
    return {out["modelKey"]:"model/gltf-binary",**{k:"image/png" for k in out["views"].values()}}
def receipt(r,execute):
    validate("Receipt",r)
    if r["requestId"]!=execute["requestId"]:raise ValueError("attempt identity differs")
    expected=outputs(execute)
    if r["state"]=="succeeded":
        actual={f["key"]:f["contentType"] for f in r["files"]}
        if len(actual)!=7 or actual!=expected:raise ValueError("key set or MIME differs")
def batch(d,start,count,frame_count):
    validate("MaskBatch",d)
    end=start+len(d["items"])
    if start>frame_count or len(d["items"])>count or end>frame_count:raise ValueError("range")
    if [x["frameIndex"] for x in d["items"]]!=list(range(start,end)):raise ValueError("not contiguous")
    if not d["items"] and start!=frame_count:raise ValueError("empty nonterminal page")
    if d.get("nextStart")!=(end if end<frame_count else None):raise ValueError("nextStart")
    if len(json.dumps({"code":0,"message":"Success","data":d},ensure_ascii=False,separators=(",",":")).encode())>8*1024**2:raise ValueError("batch byte budget")
def list_response(d,request):
    validate("Jobs",d);validate("TasksRequest",request)
    total=d["summary"][request["phase"]] if "phase" in request else sum(d["summary"].values())
    if d["total"]!=total:raise ValueError("total versus summary")
    if len(d["items"])!=max(0,min(request["pageSize"],total-(request["page"]-1)*request["pageSize"])):raise ValueError("page length")
    if any("phase" in request and x["phase"]!=request["phase"] or "sourceType" in request and x["sourceType"] not in ({"image","video"} if request["sourceType"]=="image_video" else {request["sourceType"]}) or "keyword" in request and request["keyword"].casefold() not in x["name"].casefold() for x in d["items"]):raise ValueError("filter")
def state(prev,observed,held):
    if observed=="unknown":return prev,held
    allowed={"accepted":{"accepted","running","delivering","succeeded","failed"},"running":{"running","delivering","succeeded","failed"},"delivering":{"delivering","succeeded","failed"},"succeeded":{"succeeded"},"failed":{"failed"}}
    if prev is not None and observed not in allowed[prev]:raise ValueError("state regression")
    if prev is None and observed not in allowed:raise ValueError("unknown state")
    return observed,held and observed not in {"delivering","succeeded","failed"}
def routes():
    assert len(spec["paths"])==14 and all(set(v)=={"post"} for v in spec["paths"].values())
    assert sum(bool(v["post"]["security"]) for v in spec["paths"].values())==6
    assert all(bool(v["post"]["security"])==("/job/" in k) for k,v in spec["paths"].items())
for name,s in S.items():Draft202012Validator.check_schema(s)
record("14 POST；仅6个 job Bearer",routes)
for path,data in spec["paths"].items():
    op=data["post"];media=next(iter(op["requestBody"]["content"].values()))
    record("request example "+path,lambda m=media:check(m["schema"],m["example"]))
    m=op["responses"]["200"]["content"].get("application/json")
    if m:
        for k,v in m.get("examples",{}).items():record("response "+k+" "+path,lambda m=m,v=v:check(m["schema"],v["value"]))
        if "example" in m:record("error "+path,lambda m=m:check(m["schema"],m["example"]))
# Structural and semantic edge cases. Only reference behavior; no server mocks called.
img=resp("image/segment"); seg=req("video/segment"); prop=resp("video/propagate"); rc=resp("reconstruction/receipt"); ex=req("reconstruction/execute"); createq=req("job/create")
record("image actual 2x2 binary PNG",lambda:mask_raw(img["maskBase64"],2,2))
record("image old wrapper rejected",lambda:validate("ImageMask",change(img,objectId="O1")),True)
record("all negative points",lambda:validate("ImageSegmentRequest",change(req("image/segment"),points=[{"x":.2,"y":.2,"positive":False}])),True)
record("coordinate >1",lambda:validate("ImageSegmentRequest",change(req("image/segment"),points=[{"x":1.1,"y":.2,"positive":True}])),True)
record("first video objectId forbidden",lambda:validate("VideoSegmentRequest",change(seg,objectId="O1")),True)
record("revision 2 without objectId",lambda:validate("VideoSegmentRequest",change(seg,expectedRevision=2)),True)
record("repair valid",lambda:validate("VideoSegmentRequest",change(seg,expectedRevision=2,objectId="O1")))
record("video ID entropy bound",lambda:validate("VideoCloseRequest",{"videoId":"V1"}),True)
record("close without requestId",lambda:validate("VideoCloseRequest",req("video/close")))
record("close legacy requestId",lambda:validate("VideoCloseRequest",change(req("video/close"),requestId=seg["requestId"])),True)
record("video decoded timeline",lambda:session(resp("video/upload")))
record("video timeline count mismatch",lambda:session(change(resp("video/upload"),frameCount=15)),True)
record("video timeline reversed",lambda:session(change(resp("video/upload"),framePtsUs=[i*40000 for i in range(15,-1,-1)])),True)
record("16 real mask PNGs",lambda:propagate(prop))
record("15 returned selected",lambda:propagate(change(prop,selected=prop["selected"][:15])),True)
record("2 total frames 16 valid",lambda:propagate(change(prop,frameCount=2)),True)
record("validCount>frameCount with false state",lambda:propagate({"revision":1,"frameCount":2,"validFrameCount":3,"canGenerate":False,"reasonCode":"TRACKING_LOST","selected":[]}),True)
record("duplicate frame index different timestamps",lambda:propagate(change(prop,selected=[prop["selected"][0],change(prop["selected"][1],frameIndex=0),*prop["selected"][2:]])),True)
record("false without reason",lambda:validate("Propagation",{"revision":1,"frameCount":16,"validFrameCount":12,"canGenerate":False,"selected":[]}),True)
record("false still returns masks",lambda:validate("Propagation",change(prop,canGenerate=False,reasonCode="TRACKING_LOST")),True)
record("valid short reason",lambda:propagate({"revision":1,"frameCount":16,"validFrameCount":12,"canGenerate":False,"reasonCode":"INSUFFICIENT_VALID_FRAMES","selected":[]}))
record("dimensions mismatch with real PNG",lambda:mask_raw(img["maskBase64"],1,2),True)
im=Image.new("L",(2,2),0); bio=io.BytesIO();im.save(bio,format="PNG"); black=base64.b64encode(bio.getvalue()).decode()
record("empty generation mask",lambda:mask_raw(black,2,2),True)
record("empty tracking preview allowed",lambda:mask_raw(black,2,2,False))
record("video page has progress",lambda:batch(resp("video/masks"),0,2,16))
record("nextStart same as start",lambda:batch(change(resp("video/masks"),nextStart=0),0,2,16),True)
record("empty nonterminal batch",lambda:batch({"revision":1,"items":[],"nextStart":0},0,2,16),True)
record("terminal empty batch",lambda:batch({"revision":1,"items":[]},16,2,16))
record("batch count31",lambda:validate("MasksRequest",change(req("video/masks"),count=31)),True)
# Schema-valid long Base64 data, byte-budget crossing. Validate envelope size rather than pixels here.
long_mask="A"*2796204
record("oversized batch total bytes",lambda:batch({"revision":1,"items":[{"frameIndex":i,"ptsUs":i,"maskBase64":long_mask} for i in range(4)],"nextStart":4},0,4,16),True)
media=b"synthetic source test bytes"
record("image create validates real digest",lambda:create(change(createq,mediaSha256=hashlib.sha256(media).hexdigest()),media))
record("media hash mismatch",lambda:create(createq,media),True)
video={**createq,"sourceType":"video","selection":{"objectId":"O1","revision":1,"width":2,"height":2,"frameCount":16,"masks":prop["selected"]}}
record("video create exact PTS mapping",lambda:create(video,pts_map=[i*40000 for i in range(16)]))
record("video PTS mismatch",lambda:create(video,pts_map=[i*40001 for i in range(16)]),True)
record("image with video selection",lambda:validate("GenerateRequest",change(createq,selection=video["selection"])),True)
record("unknown + computeFinished rejected",lambda:validate("Receipt",{"requestId":ex["requestId"],"state":"unknown","computeFinished":True}),True)
record("accepted no progress",lambda:validate("Receipt",{"requestId":ex["requestId"],"state":"accepted"}))
record("delivering valid without boolean",lambda:validate("Receipt",{"requestId":ex["requestId"],"state":"delivering"}))
record("7 matching files",lambda:receipt(rc,ex))
record("7 identical artifact records",lambda:receipt(change(rc,files=[rc["files"][0]]*7),ex),True)
wrong=copy(rc);wrong["files"][2]["key"]=wrong["files"][1]["key"];wrong["files"][2]["sha256"]="f"*64
record("same artifact key different digest semantic rejection",lambda:receipt(wrong,ex),True)
wrong=copy(rc);wrong["files"][2]["key"]="other/path.png"
record("7 distinct but wrong output keys",lambda:receipt(wrong,ex),True)
record("6 artifact records",lambda:receipt(change(rc,files=rc["files"][:6]),ex),True)
record("failed missing errorMessage",lambda:validate("Receipt",{"requestId":ex["requestId"],"state":"failed","errorCode":"DELIVERY_FAILED"}),True)
record("PNG 8MiB cap",lambda:validate("Artifact",change(rc["files"][1],bytes=8388609)),True)
record("bad output prefix traversal",lambda:outputs(change(ex,output={**ex["output"],"modelKey":"some/../escape.glb"})),True)
record("unknown keeps active slot",lambda:(_ for _ in ()).throw(ValueError()) if state("running","unknown",True)!=("running",True) else None)
record("delivering releases",lambda:(_ for _ in ()).throw(ValueError()) if state("running","delivering",True)!=("delivering",False) else None)
record("delivering cannot return running",lambda:state("delivering","running",False),True)
record("terminal cannot return running",lambda:state("succeeded","running",False),True)
record("running attempt zero",lambda:validate("JobResult",{"jobId":"J1","phase":"running","attemptNo":0}),True)
record("upload_failed attempt0 valid",lambda:validate("JobResult",{"jobId":"J1","phase":"upload_failed","attemptNo":0,"errorCode":"UPLOAD_INTERRUPTED"}))
record("queued attempt0 rejected",lambda:validate("JobResult",{"jobId":"J1","phase":"queued","attemptNo":0}),True)
record("failed retry real eligibility field",lambda:validate("JobDetail",resp("job/detail")))
record("image canRetry true needs expiry",lambda:validate("JobDetail",omit(resp("job/detail"),"inputExpiresAt")),True)
record("text canRetry without media expiry",lambda:validate("JobDetail",change(omit(resp("job/detail"),"inputExpiresAt"),sourceType="text")))
record("running canRetry true invalid",lambda:validate("JobSummary",change(resp("job/list")["items"][0],canRetry=True)),True)
record("common source text filter",lambda:validate("TasksRequest",change(req("job/list"),sourceType="text")))
record("list summary consistent",lambda:list_response(resp("job/list"),req("job/list")))
record("summary.total mismatch",lambda:list_response(change(resp("job/list"),total=99),req("job/list")),True)
record("preview attempt required",lambda:validate("PreviewRequest",omit(req("job/preview"),"attemptNo")),True)
record("discard cannot change name",lambda:validate("DecideRequest",change(req("job/decide"),action="discard")),True)
record("discard plain",lambda:validate("DecideRequest",change(omit(req("job/decide"),"name"),action="discard")))
record("already prefixed model name",lambda:validate("DecideRequest",change(req("job/decide"),name="SINGLE-test")),True)
record("blank model suffix",lambda:validate("DecideRequest",change(req("job/decide"),name="   ")),True)
record("nonzero envelope cannot carry data",lambda:validate("BusinessError",{"code":409,"message":"Conflict","data":{}}),True)
# V2.3 added reference scenarios. These are contract invariants, not implemented service tests.
record("Execute success cannot be unknown",lambda:validate("ExecuteReceipt",{"requestId":ex["requestId"],"state":"unknown"}),True)
record("Receipt observation can be unknown",lambda:validate("Receipt",{"requestId":ex["requestId"],"state":"unknown"}))
record("first receipt terminal releases",lambda:(_ for _ in ()).throw(ValueError()) if state(None,"failed",True)!=("failed",False) else None)
record("first receipt succeeded releases",lambda:(_ for _ in ()).throw(ValueError()) if state(None,"succeeded",True)!=("succeeded",False) else None)
record("first receipt delivering releases",lambda:(_ for _ in ()).throw(ValueError()) if state(None,"delivering",True)!=("delivering",False) else None)
record("first unknown does not establish state",lambda:(_ for _ in ()).throw(ValueError()) if state(None,"unknown",True)!=(None,True) else None)
record("duplicate terminal never reacquires",lambda:(_ for _ in ()).throw(ValueError()) if state("succeeded","succeeded",False)!=("succeeded",False) else None)
record("unknown after delivering stays released",lambda:(_ for _ in ()).throw(ValueError()) if state("delivering","unknown",False)!=("delivering",False) else None)
record("first delivering->failed releases once",lambda:(_ for _ in ()).throw(ValueError()) if state("delivering","failed",False)!=("failed",False) else None)

record("image_video combined filter accepted",lambda:validate("TasksRequest",change(req("job/list"),sourceType="image_video")))
combined=resp("job/list");combined["items"][1]["sourceType"]="image"
record("image_video combined returns both",lambda:list_response(combined,change(req("job/list"),sourceType="image_video")))
record("image filter rejects video",lambda:list_response(combined,change(req("job/list"),sourceType="image")),True)
record("combined filter not a returned actual source",lambda:validate("JobSummary",change(combined["items"][1],sourceType="image_video")),True)
record("name prefix hidden by whitespace rejected",lambda:validate("DecideRequest",change(req("job/decide"),name="  SINGLE-example")),True)
record("name suffix 128 chars",lambda:validate("DecideRequest",change(req("job/decide"),name="a"*128)))
record("name suffix 129 chars",lambda:validate("DecideRequest",change(req("job/decide"),name="a"*129)),True)
record("preview does not allow arbitrary object key",lambda:validate("PreviewRequest",change(req("job/preview"),key="assets/A1/model.glb")),True)
record("upload media and selection distinct",lambda:outputs(change(ex,input=change(ex["input"],selectionKey=ex["input"]["mediaKey"]))),True)
record("output key cannot overwrite input",lambda:outputs(change(ex,output=change(ex["output"],modelKey=ex["input"]["mediaKey"]))),True)
record("output invalid double slash",lambda:outputs(change(ex,output=change(ex["output"],modelKey="a//b.glb"))),True)
record("output trailing slash",lambda:outputs(change(ex,output=change(ex["output"],modelKey="a/b/"))),True)
big_session={"videoId":resp("video/upload")["videoId"],"width":4096,"height":4096,"frameCount":1000,"framePtsUs":[i*10000 for i in range(1000)],"durationUs":10000000,"expiresAt":resp("video/upload")["expiresAt"],"frameRateMode":"constant"}
record("aggregate 16.7 billion decoded pixels rejected",lambda:session(big_session),True)
record("video beyond 180s rejected",lambda:session(change(resp("video/upload"),durationUs=180_000_001)),True)
record("VFR increasing irregular timeline",lambda:session(change(resp("video/upload"),framePtsUs=[0,11000,44000,55000,44000+55000,120000,160000,200000,250000,300000,350000,400000,450000,500000,550000,600000],frameRateMode="variable")))
def offset_index(samples,first_sample,observed):
    relative=observed-first_sample
    candidates=[i for i,p in enumerate(samples) if p<=relative]
    if not candidates or relative<0:raise ValueError("timeline before start")
    return candidates[-1]
record("nonzero first media PTS normalized",lambda:(_ for _ in ()).throw(ValueError()) if offset_index([0,15000,40000],1_200_000,1_240_000)!=2 else None)
record("media callback before first sample rejected",lambda:offset_index([0,15000,40000],1_200_000,1_100_000),True)
def prefix_ledger():
    # compare-and-set reference; independent keys per owner, the active manifest is committed only by current fence.
    ledger={"fence":1,"owner":"old","state":"uploading","attempts":0,"key":None}
    def reserve(owner):
        ledger.update(fence=ledger["fence"]+1,owner=owner,state="uploading")
        return (ledger["fence"],owner)
    def complete(ticket,key):
        if ticket!=(ledger["fence"],ledger["owner"]) or ledger["state"]!="uploading":raise ValueError("stale upload owner")
        ledger.update(state="queued",attempts=1,key=key)
    old=(1,"old");new=reserve("new")
    try:complete(old,"tmp/old/media.mp4")
    except ValueError:pass
    else:raise ValueError("stale owner published")
    complete(new,"tmp/new/media.mp4")
    assert ledger["attempts"]==1 and ledger["key"]=="tmp/new/media.mp4"
    try:complete(new,"tmp/new/media.mp4")
    except ValueError:pass
    else:raise ValueError("duplicate changed committed attempt")
record("stale upload fence and duplicate completion rejected",prefix_ledger)
def provider_replay():
    # reference durable record semantics. A real distributed provider must prove this independently.
    entries={}; starts=0
    def execute(d):
        nonlocal starts
        fingerprint=hashlib.sha256(json.dumps(d,sort_keys=True,separators=(",",":")).encode()).hexdigest()
        identifier=d["requestId"]
        if identifier in entries:
            if entries[identifier]!=fingerprint:raise ValueError("payload mismatch")
            return
        entries[identifier]=fingerprint
        starts+=1
    execute(ex);execute(ex)
    assert starts==1
    try:execute(change(ex,output=change(ex["output"],modelKey="other/model.glb")))
    except ValueError:pass
    else:raise ValueError("same UUID accepted different output allocation")
    assert starts==1
record("same execute UUID exact replay and mismatch behavior",provider_replay)
# Real byte fixtures: small GLB with an embedded triangle and six actual 512x360 PNGs.
def small_glb(external=False):
    blob=struct.pack("<9f",0,0,0,1,0,0,0,1,0)
    buf={"byteLength":len(blob)}
    if external:buf["uri"]="https://invalid.example/malicious.bin"
    doc={"asset":{"version":"2.0"},"scene":0,"scenes":[{"nodes":[0]}],"nodes":[{"mesh":0}],
         "meshes":[{"primitives":[{"attributes":{"POSITION":0}}]}],"buffers":[buf],
         "bufferViews":[{"buffer":0,"byteOffset":0,"byteLength":len(blob),"target":34962}],
         "accessors":[{"bufferView":0,"componentType":5126,"count":3,"type":"VEC3","min":[0,0,0],"max":[1,1,0]}]}
    binary_json=json.dumps(doc,separators=(",",":")).encode()
    binary_json+=b" "*((-len(binary_json))%4)
    chunks=struct.pack("<I4s",len(binary_json),b"JSON")+binary_json+struct.pack("<I4s",len(blob),b"BIN\x00")+blob
    return struct.pack("<4sII",b"glTF",2,12+len(chunks))+chunks
def glb_fixture_parse(raw):
    if len(raw)<20:raise ValueError("too short")
    magic,ver,amount=struct.unpack_from("<4sII",raw)
    if magic!=b"glTF" or ver!=2 or amount!=len(raw):raise ValueError("header")
    i=12;parts=[]
    while i<len(raw):
        if i+8>len(raw):raise ValueError("missing chunk header")
        length,kind=struct.unpack_from("<I4s",raw,i);i+=8
        if length%4 or i+length>len(raw):raise ValueError("invalid chunk length")
        parts.append((kind,raw[i:i+length]));i+=length
    if len(parts)!=2 or parts[0][0]!=b"JSON" or parts[1][0]!=b"BIN\x00":raise ValueError("embedded GLB chunk layout")
    doc=json.loads(parts[0][1]);buffers=doc["buffers"]
    if doc["asset"]["version"]!="2.0" or len(buffers)!=1 or "uri" in buffers[0] or buffers[0]["byteLength"]>len(parts[1][1]):raise ValueError("external or invalid buffer")
    if any("uri" in image for image in doc.get("images",[])):raise ValueError("external image")
    for view in doc["bufferViews"]:
        if view["buffer"]!=0 or view.get("byteOffset",0)+view["byteLength"]>buffers[0]["byteLength"]:raise ValueError("buffer view overflow")
    if not doc.get("meshes"):raise ValueError("no mesh")
def preview_png(size=(512,360)):
    im=Image.new("RGB",size,(30,50,80));bio=io.BytesIO();im.save(bio,format="PNG");return bio.getvalue()
artifact_keys=outputs(ex)
blobs={key:(small_glb() if kind=="model/gltf-binary" else preview_png()) for key,kind in artifact_keys.items()}
def manifest_from_blobs(blobs):
    return {"requestId":ex["requestId"],"state":"succeeded","files":[{"key":k,"contentType":artifact_keys[k],"sha256":hashlib.sha256(v).hexdigest(),"bytes":len(v)} for k,v in blobs.items()]}
def readback(r,store):
    receipt(r,ex)
    for artifact in r["files"]:
        raw=store[artifact["key"]]
        if len(raw)!=artifact["bytes"] or hashlib.sha256(raw).hexdigest()!=artifact["sha256"]:raise ValueError("readback byte mismatch")
        if artifact["contentType"]=="model/gltf-binary":glb_fixture_parse(raw)
        else:
            with Image.open(io.BytesIO(raw)) as image:
                if image.format!="PNG" or image.mode not in ("RGB","RGBA") or image.size!=(512,360):raise ValueError("preview format")
                image.verify()
            with Image.open(io.BytesIO(raw)) as image:image.load()
real_manifest=manifest_from_blobs(blobs)
record("actual GLB chunks and six real PNG byte digest verification",lambda:readback(real_manifest,blobs))
record("only matching 7 key set with actual bytes",lambda:readback(real_manifest,omit(blobs,ex["output"]["modelKey"])),True)
b=change(blobs,**{ex["output"]["modelKey"]:small_glb(True)})
record("external GLB URI rejected even with matching digest",lambda:readback(manifest_from_blobs(b),b),True)
b=change(blobs,**{ex["output"]["modelKey"]:b"glTF"+b"\x00"*20})
record("invalid GLB body rejected even with matching digest",lambda:readback(manifest_from_blobs(b),b),True)
b=change(blobs,**{ex["output"]["views"]["front"]:preview_png((100,100))})
record("wrong preview dimensions rejected even with matching digest",lambda:readback(manifest_from_blobs(b),b),True)
b=change(blobs,**{ex["output"]["views"]["front"]:preview_png((100,100))})
record("changed object bytes rejected despite original success",lambda:readback(real_manifest,b),True)
def attachment_cutover():
    # reference linearization: writer builds a complete candidate and atomically advances manifest;
    # readers compare revision and authorization after I/O.
    manifest={"revision":0,"files":("old-model","old-preview"),"deleted":False}
    old_read=manifest.copy(); candidate=("new-model","new-preview")
    assert manifest["files"]==old_read["files"]
    manifest.update(revision=1,files=candidate)
    assert manifest["files"]==candidate
    def authorize(pinned,actual):
        if pinned["revision"]!=actual["revision"] or actual["deleted"]:raise ValueError("stale or hidden")
    try:authorize(old_read,manifest)
    except ValueError:pass
    else:raise ValueError("old read escaped fence")
    authorize(manifest.copy(),manifest)
record("candidate manifest atomic visibility and stale preview fence",attachment_cutover)
record("HTTP200 business conflict, not standalone HTTP409",lambda:(_ for _ in ()).throw(ValueError()) if "409" in endpoint("job/decide")["responses"] else None)
record("B operation private servers",lambda:(_ for _ in ()).throw(ValueError()) if not all("internal" in endpoint(p)["servers"][0]["url"] for p in ["reconstruction/execute","reconstruction/receipt"]) else None)
def decision_ledger():
    subjects={}; keys={}
    def decide(asset,workspace,actor,request_id,action,name):
        k=(workspace,actor,request_id)
        fingerprint=(asset,action,name)
        if k in keys:
            if keys[k][0]!=fingerprint:raise ValueError("idempotency conflict")
            return keys[k][1]
        if asset in subjects:raise ValueError("already decided")
        snapshot={"assetId":asset,"state":action,"name":name}
        subjects[asset]=snapshot
        keys[k]=(fingerprint,dict(snapshot))
        return snapshot
    a=decide("A1","W1","NT1","ID1","saved","SINGLE-x")
    a["name"]="SINGLE-changed"
    assert decide("A1","W1","NT1","ID1","saved","SINGLE-x")["name"]=="SINGLE-x"
    for args in [("A1","W1","NT1","ID2","saved","SINGLE-x"),("A2","W1","NT1","ID1","saved","SINGLE-y"),("A1","W1","NT1","ID1","discarded","SINGLE-x")]:
        try:decide(*args)
        except ValueError:pass
        else:raise ValueError("decision idempotency not fenced")
record("decision replay immutable; new ID after decision and cross-asset key conflict",decision_ledger)
print("Image2CAD V2.3 — structural & reference business contract validation")
print("No real HTTP, upstream, PG/MinIO or load test. Fixtures are synthetic.")
print(f"{len(results)} assertions passed (positive & deliberate negative cases).")
for a,b in results:print(f"{b:<23} {a}")
