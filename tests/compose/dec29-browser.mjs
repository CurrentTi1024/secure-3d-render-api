/** Dec 29 browser -> official OAuth/Dex -> real API/PG/MinIO/worker/Render.
 * Only the two CAD producers are synthetic. No page.route, mocked HTTP or DB replacement.
 * This script intentionally accepts only the disposable, loopback OAuth fixture.
 */
import assert from "node:assert/strict";
import {createHash, randomUUID} from "node:crypto";
import {createRequire} from "node:module";
import {readFileSync, writeFileSync, mkdirSync} from "node:fs";
import {execFileSync} from "node:child_process";
import path from "node:path";

assert.equal(process.env.WORKSHOP_COMPOSE_FIXTURE, "1");
const origin = new URL(process.env.WORKSHOP_E2E_ORIGIN);
assert.equal(origin.protocol, "http:");
assert.equal(origin.hostname, "127.0.0.1");
assert.equal(origin.pathname, "/");
const project = process.env.WORKSHOP_OAUTH2_PROJECT;
assert(/^workshop-[a-z0-9_-]+$/.test(project));
const fe = createRequire(path.resolve(process.env.WORKSHOP_E2E_FRONTEND, "package.json"));
const {chromium} = fe("playwright-core");
const evidenceDir = process.env.WORKSHOP_E2E_EVIDENCE;
assert(evidenceDir);
mkdirSync(evidenceDir, {recursive:true});
const crypto = buffer => createHash("sha256").update(buffer).digest("hex");
const dbContainer=project+"-postgres-1";
const docker=args=>execFileSync("docker",args,{encoding:"utf8",stdio:["ignore","pipe","pipe"]}).trim();
function sql(query){
  assert.equal(docker(["inspect",dbContainer,"--format",'{{index .Config.Labels "com.docker.compose.project"}}']),project);
  return docker(["exec",dbContainer,"psql","-U","workshop","-d","robotic-3d-workbench","-Atq","-v","ON_ERROR_STOP=1","-c",query]);
}
async function pickFile(page,button,files){
  const chooser=page.waitForEvent("filechooser",{timeout});
  await button.click({timeout});
  await (await chooser).setFiles(files);
}
const timeout=120_000;
const prefix="Dec29-"+randomUUID().slice(0,8);
const viewOrder=["iso","front","back","left","right","top","bottom"];
const memberEmail="local-fixture-member@example.test";
const adminEmail="local-fixture-admin@example.test";
const actualVideo=readFileSync(process.env.WORKSHOP_E2E_VIDEO);
const evidence={passed:false, steps:[], requests:0, errors:[], rawModelLeaks:[]};
const record=(name,details={})=>{evidence.steps.push({name,...details});console.log("PASS",name,JSON.stringify(details));};
const browser=await chromium.launch({executablePath:process.env.WORKSHOP_CHROMIUM,headless:true,args:["--no-proxy-server"]});
let currentPage;
const contexts=[];
async function login(email){
  const ctx=await browser.newContext({viewport:{width:1440,height:1000},acceptDownloads:true});
  contexts.push(ctx);
  const page=await ctx.newPage();
  currentPage=page;
  await page.goto(origin.href,{waitUntil:"domcontentloaded"});
  await page.locator('input[name="login"]').fill(email);
  await page.locator('input[name="password"]').fill("workshop-test-password");
  await page.locator('button[type="submit"]').click();
  await page.waitForURL(u=>u.pathname==="/dex/approval"||(u.origin===origin.origin&&u.pathname==="/"),{timeout});
  if(new URL(page.url()).pathname==="/dex/approval") await page.getByRole("button",{name:"Grant Access"}).click();
  await page.waitForURL(u=>u.origin===origin.origin&&u.pathname==="/",{timeout});
  assert((await ctx.cookies()).some(c=>c.name==="_oauth2_proxy"&&c.httpOnly));
  assert.equal(await page.evaluate(()=>Boolean(window.workshopIdentity)),false);
  return {ctx,page};
}
async function call(session,route,body={},expected=0){
  const res=await session.ctx.request.post(new URL("/api/workbench/v1/"+route,origin).href,{data:body,timeout});
  assert.equal(res.status(),200,route+" HTTP "+res.status());
  const json=await res.json();
  assert.equal(json.code,expected,route+": "+JSON.stringify(json).slice(0,500));
  return json.data;
}
function post(page,route){
  return page.waitForResponse(r=>r.url().endsWith("/"+route)&&r.request().method()==="POST",{timeout});
}
async function read(response,name){
  const res=await response;
  assert.equal(res.status(),200,name);
  const json=await res.json();
  assert.equal(json.code,0,name+": "+JSON.stringify(json).slice(0,500));
  return json.data;
}
async function go(page,route){currentPage=page;await page.goto(new URL(route+(route.includes("?")?"&":"?")+"lang=zh-TW",origin).href,{waitUntil:"domcontentloaded"});}
async function shot(page,name){await page.screenshot({path:path.join(evidenceDir,name+".png"),fullPage:true});}
async function jobReady(session,jobId,expectedAttemptNo=1){
  const end=Date.now()+180_000;
  let job;
  while(Date.now()<end){
    job=await call(session,"job/detail",{jobId});
    if(job.phase==="pending_review"){
      assert.deepEqual(job.availableViews,viewOrder);
      assert.equal(job.attemptNo,expectedAttemptNo);
      return job;
    }
    assert.notEqual(job.phase,"failed",JSON.stringify(job));
    await new Promise(r=>setTimeout(r,1000));
  }
  throw Error("Job did not settle: "+JSON.stringify(job));
}
async function jobSaveAndOpen(session,job,label){
  const p=session.page;
  for(const view of viewOrder){
    const res=await session.ctx.request.post(new URL("/api/workbench/v1/job/preview",origin).href,{data:{jobId:job.jobId,attemptNo:job.attemptNo,view},timeout});
    assert.equal(res.status(),200,view);
    assert.match(res.headers()["content-type"],/^image\/png/);
    assert.equal((await res.body()).subarray(0,8).toString("hex"),"89504e470d0a1a0a");
  }
  await go(p,"/tasks/"+job.jobId);
  const gallery=p.locator(".asset-six-modal .six-gallery-view");
  await gallery.first().waitFor({timeout});
  assert.equal(await gallery.count(),7);
  assert.match(await gallery.first().getAttribute("aria-label"),/等角/);
  const button=p.locator(".asset-six-modal .generation-controls .primary");
  await button.waitFor({timeout});
  await gallery.first().click({trial:true,timeout});
  await shot(p,label+"-seven-views");
  const saved=post(p,"job/decide");
  await button.click({timeout});
  const asset=await read(saved,"job save");
  assert(asset.assetId);
  await p.waitForURL(/\/editor\/models\//u,{timeout});
  await p.locator('[data-frame-bitmap="composite"]').first().waitFor({timeout});
  record(label+": seven ISO-first PNGs, actual UI save and live Render reopen",{jobId:job.jobId,assetId:asset.assetId});
  return asset.assetId;
}
function boxGLB(extension=false){
  const points=[-.1,-.1,-.1,.1,-.1,-.1,.1,.1,-.1,-.1,.1,-.1,-.1,-.1,.1,.1,-.1,.1,.1,.1,.1,-.1,.1,.1];
  const faces=[0,2,1,0,3,2,4,5,6,4,6,7,0,1,5,0,5,4,1,2,6,1,6,5,2,3,7,2,7,6,3,0,4,3,4,7];
  const bin=Buffer.alloc(points.length*4+faces.length*2);
  points.forEach((n,i)=>bin.writeFloatLE(n,i*4));faces.forEach((n,i)=>bin.writeUInt16LE(n,points.length*4+i*2));
  const primitive={attributes:{POSITION:0},indices:1,material:0,...(extension?{extensions:{FB_ngon_encoding:{}}}:{})};
  const doc={asset:{version:"2.0"},scene:0,scenes:[{nodes:[0]}],nodes:[{mesh:0}],meshes:[{primitives:[primitive]}],
    materials:[{pbrMetallicRoughness:{baseColorFactor:[.23,.51,.76,1],metallicFactor:0,roughnessFactor:.7}}],
    buffers:[{byteLength:bin.length}],bufferViews:[{buffer:0,byteOffset:0,byteLength:points.length*4,target:34962},{buffer:0,byteOffset:points.length*4,byteLength:faces.length*2,target:34963}],
    accessors:[{bufferView:0,componentType:5126,count:8,type:"VEC3",min:[-.1,-.1,-.1],max:[.1,.1,.1]},{bufferView:1,componentType:5123,count:faces.length,type:"SCALAR",min:[0],max:[7]}],
    ...(extension?{extensionsUsed:["FB_ngon_encoding"]}:{})};
  const raw=Buffer.from(JSON.stringify(doc)),json=Buffer.concat([raw,Buffer.alloc((4-raw.length%4)%4,32)]);
  const chunk=(b,t)=>{const h=Buffer.alloc(8);h.writeUInt32LE(b.length,0);h.writeUInt32LE(t,4);return Buffer.concat([h,b]);};
  const head=Buffer.alloc(12);head.write("glTF");head.writeUInt32LE(2,4);head.writeUInt32LE(12+8+json.length+8+bin.length,8);
  return Buffer.concat([head,chunk(json,0x4e4f534a),chunk(bin,0x004e4942)]);
}
function articulatedZIP(){
  const script=String.raw`import io,sys,zipfile
raw=sys.stdin.buffer.read()
urdf="""<robot name="fixture"><link name="base"><visual><geometry><box size=".2 .2 .2"/></geometry></visual></link>
<link name="arm"><visual><geometry><mesh filename="visual/arm.glb"/></geometry></visual><collision><geometry><mesh filename="collision/arm.stl"/></geometry></collision></link>
<link name="flange"><visual><geometry><mesh filename="visual/arm.glb" scale=".5 .5 .5"/></geometry></visual></link>
<joint name="hinge" type="revolute"><parent link="base"/><child link="arm"/><origin xyz="0 0 .24"/><axis xyz="0 1 0"/><limit lower="-1" upper="1" effort="10" velocity="1"/></joint>
<joint name="tool_mount" type="fixed"><parent link="arm"/><child link="flange"/><origin xyz="0 0 .20"/></joint></robot>"""
# A valid closed tetrahedral collision mesh; visual GLB remains independent.
verts=[(0.,0.,0.),(.1,0.,0.),(0.,.1,0.),(0.,0.,.1)]
faces=[(0,2,1),(0,1,3),(1,2,3),(2,0,3)]
stl="solid arm\n"+"".join("facet normal 0 0 0\nouter loop\n"+"".join("vertex %s %s %s\n"%verts[i] for i in face)+"endloop\nendfacet\n" for face in faces)+"endsolid arm\n"
out=io.BytesIO()
with zipfile.ZipFile(out,"w") as archive:
    archive.writestr("robot.urdf",urdf)
    archive.writestr("visual/arm.glb",raw)
    archive.writestr("collision/arm.stl",stl)
sys.stdout.buffer.write(out.getvalue())
`;
  return execFileSync("python",["-c",script],{input:boxGLB(),maxBuffer:1024*1024});
}
async function importNative(session,buffer,filename,mimeType,name){
  const p=session.page;
  await go(p,"/models");
  await p.getByRole("button",{name:"匯入模型",exact:true}).click({timeout});
  const modal=p.locator(".model-import-modal");
  await modal.locator("input[type=file]").setInputFiles({name:filename,mimeType,buffer});
  await modal.locator(".model-name-control input").fill(name);
  const response=post(p,"asset/import");
  await modal.locator("form button[type=submit]").click({timeout});
  const data=await read(response,"native GLB import");
  assert(data.id || data.assetId);
  const id=data.id||data.assetId;
  await go(p,"/editor/models/"+id);
  await p.locator('[data-frame-bitmap="composite"]').first().waitFor({timeout});
  return {id,data};
}

async function importBox(session,extension,name){
  return importNative(session,boxGLB(extension),name+".glb","model/gltf-binary",name);
}
const frameCanvas=p=>p.locator(".stage-assembly-canvas");
const currentFrame=p=>p.locator('[data-frame-layer="current"] [data-frame-bitmap="composite"]');
const currentMotion=p=>p.locator('[data-frame-layer="current"] canvas[data-frame-motion]');
async function readyEditor(p){
  await p.locator(".stage-assembly-canvas[aria-busy=false]").waitFor({timeout});
  await currentFrame(p).waitFor({timeout});
}
async function frameAfter(p,action,predicate=()=>true){
  const response=p.waitForResponse(r=>r.url().endsWith("/editor/frame")&&r.request().method()==="POST"&&
    predicate(r.request().postDataJSON()),{timeout});
  // A UI assertion can fail before a response is triggered. Observe the wait
  // immediately so a later timeout cannot mask that original assertion.
  response.catch(()=>{});
  await action();
  const res=await response, data=await read(res,"real editor frame");
  if(data.imageBase64){
    const bytes=Buffer.from(data.imageBase64,"base64");
    assert.equal(bytes.subarray(0,8).toString("hex"),"89504e470d0a1a0a");
    const request=res.request().postDataJSON();
    assert.deepEqual([bytes.readUInt32BE(16),bytes.readUInt32BE(20)],request.viewport);
    await p.waitForFunction(seq=>document.querySelector(".stage-assembly-canvas")?.getAttribute("data-frame")===String(seq),data.frameSeq,{timeout});
    await readyEditor(p);
    assert.equal(await hashFromDOM(p),crypto(bytes),"promoted raster must match the authoritative response");
    assert.equal(await currentMotion(p).isVisible(),false,"transition ends on decoded authoritative frame");
    return {request,data,hash:crypto(bytes)};
  }
  return {request:res.request().postDataJSON(),data};
}
async function dragFromImage(p,dx,dy,{button="left",during}={}){
  const b=await currentFrame(p).boundingBox();
  assert(b);
  const x=b.x+b.width/2,y=b.y+b.height/2;
  await p.mouse.move(x,y);
  let requestCount=0;
  const countFrame=request=>{
    if(request.method()==="POST"&&request.url().endsWith("/editor/frame"))requestCount++;
  };
  p.on("request",countFrame);
  await p.mouse.down({button});
  try{
    const motion=currentMotion(p);
    const snapshots=[];
    for(const fraction of [1/3,2/3,1]){
      await p.mouse.move(x+dx*fraction,y+dy*fraction,{steps:3});
      await motion.waitFor({timeout});
      const previous=snapshots.at(-1);
      if(previous)await p.waitForFunction(old=>{
        const canvas=document.querySelector('[data-frame-layer="current"] canvas[data-frame-motion]');
        return canvas&&!canvas.hidden&&canvas.toDataURL()!==old;
      },previous,{timeout});
      snapshots.push(await motion.evaluate(canvas=>canvas.toDataURL()));
    }
    assert.equal(new Set(snapshots).size,3,"drag produces distinct local Canvas2D raster frames");
    assert.equal(requestCount,0,"pointer movement must not request backend Render");
    if(during)await during();
    assert.equal(requestCount,0,"held pointer must not request backend Render");
  }finally{
    p.off("request",countFrame);
    await p.mouse.up({button});
  }
}
const hashFromDOM=async p=>crypto(Buffer.from((await currentFrame(p).getAttribute("src")).split(",")[1],"base64"));

try{
  const member=await login(memberEmail),p=member.page;
  const who=await call(member,"access/context");
  assert.equal(who.actorNt,"local-fixture-member");
  assert.equal(who.isAdmin,false);
  assert(who.activeTeamId&&who.permissions.canEdit);
  assert.equal(who.features.multiImageGeneration,true);
  assert.equal(who.features.surfaceCut,true);
  assert.deepEqual(who.mediaLimits,{imageMaxBytes:10000000,videoMaxBytes:200000000,videoMaxSeconds:180,interactiveRetryBaseSeconds:10,imageFileTypes:[{mimeType:"image/jpeg",extensions:[".jpg",".jpeg"]},{mimeType:"image/png",extensions:[".png"]}],videoFileTypes:[{mimeType:"video/mp4",extensions:[".mp4"]},{mimeType:"video/webm",extensions:[".webm"]}]});
  assert.equal(who.features.multiImageMaxImages,16);
  assert.equal(who.features.multiImageMaxBytes,104857600);
  record("Signed OAuth session and real roster/capability lookup");

  const calls=[], bodyAudit=[];
  p.on("response",r=>{
    const u=new URL(r.url());
    if(!u.pathname.startsWith("/api/"))return;
    const ct=r.headers()["content-type"]||"";
    if(/model\/|application\/(octet-stream|zip)|model\/gltf|application\/urdf/i.test(ct))
      evidence.rawModelLeaks.push(u.pathname+":"+ct);
    if(!u.pathname.startsWith("/api/workbench/v1/")||!ct.includes("application/json"))return;
    bodyAudit.push(r.json().then(doc=>{
      const scan=(value)=>{
        if(Array.isArray(value))value.forEach(scan);
        else if(value&&typeof value==="object")for(const [key,v] of Object.entries(value)){
          if(/^(bucket|modelKey|mediaKey|fileManifest|sourceMaterial|source_material|presignedUrl|signedUrl|renderGlb|meshBytes|objectKey|modelBytes)$/i.test(key))
            evidence.rawModelLeaks.push(u.pathname+":"+key);
          scan(v);
        } else if(typeof value==="string"&&/(?:[?&]X-Amz-(?:Signature|Credential)=|^data:model\/|^data:application\/octet-stream|^robotic_workshop\/)/i.test(value))
          evidence.rawModelLeaks.push(u.pathname+":raw-model URL");
      };
      scan(doc);
    }).catch(()=>{}));
  });
  p.on("request",r=>{
    const u=new URL(r.url());
    if(!u.pathname.startsWith("/api/"))return;
    const h=r.headers();
    calls.push({path:u.pathname,auth:!!h.authorization,internal:h["x-api-key"]==="test-internal",public:h["x-api-key"]==="test-browser"});
    evidence.requests++;
  });
  p.on("pageerror",e=>evidence.errors.push(e.message));
  // Live DBA changes: no browser A request for invalid size or duration,
  // no service restart or mocked route. Restore isolated defaults before jobs.
  sql("UPDATE workbench.common_configs SET config_value='1'::jsonb,updated_at=clock_timestamp() WHERE config_group='workbench_policy' AND config_key IN ('image_max_mb','video_max_seconds')");
  try{
    await go(p,"/generate/image");
    const constrained=await call(member,"access/context");
    assert.equal(constrained.mediaLimits.imageMaxBytes,1000000);
    assert.equal(constrained.mediaLimits.videoMaxSeconds,1);
    const before=calls.filter(c=>c.path.startsWith("/api/image2cad/v1/")).length;
    await p.getByTestId("media-mode-single").click({timeout});
    await pickFile(p,p.getByTestId("media-upload"),{name:"oversized.png",mimeType:"image/png",buffer:Buffer.alloc(1000001)});
    await p.getByRole("alert").filter({hasText:/1 MB/}).first().waitFor({timeout});
    assert.equal(calls.filter(c=>c.path.startsWith("/api/image2cad/v1/")).length,before);
    await p.getByTestId("media-mode-video").click({timeout});
    await pickFile(p,p.getByTestId("media-upload"),{name:"too-long.mp4",mimeType:"video/mp4",buffer:actualVideo});
    await p.getByText("影片超過 1 秒，請先裁短再上傳。",{exact:true}).waitFor({timeout});
    assert.equal(await p.getByRole("button",{name:"重新讀取影片",exact:true}).count(),0);
    assert.equal(calls.filter(c=>c.path.startsWith("/api/image2cad/v1/")).length,before);
    await shot(p,"duration-preflight-db-policy");
    record("Live DB photo size and actual local video duration rejected before any provider API");
  } finally{
    sql("UPDATE workbench.common_configs SET config_value=CASE config_key WHEN 'image_max_mb' THEN '10'::jsonb ELSE '180'::jsonb END,updated_at=clock_timestamp() WHERE config_group='workbench_policy' AND config_key IN ('image_max_mb','video_max_seconds')");
  }
  await go(p,"/generate/image");
  const files=await p.evaluate(()=>{
    const c=document.createElement("canvas");c.width=64;c.height=64;
    const g=c.getContext("2d");
    return ["#385fac","#aa6231","#407e53","#ad447e","#873ab2","#4097aa","#aa9530","#243c78"].map(color=>{
      g.fillStyle="#f3f5f8";g.fillRect(0,0,64,64);g.fillStyle=color;g.fillRect(8,8,48,48);
      return c.toDataURL("image/png").split(",")[1];
    });
  });
  const photos=files.map((s,i)=>({name:"angle-"+(i+1)+".png",mimeType:"image/png",buffer:Buffer.from(s,"base64")}));
  // Exercise the actual single-photo entry and its callback/review path too.
  await p.getByTestId("media-mode-single").click({timeout});
  await pickFile(p,p.getByTestId("media-upload"),photos[0]);
  await p.locator(".generation-photo").click({timeout});
  const singleSegment=post(p,"image/segment");
  await p.getByRole("button",{name:"分割預覽",exact:true}).click({timeout});
  const singleMask=await read(singleSegment,"single photo segmentation");
  await p.locator("canvas[role=img]").waitFor({timeout});
  await p.locator(".model-name-control input").fill(prefix+"-Single");
  const singleResponse=post(p,"job/create");
  await p.locator(".generation-submit").click({timeout});
  const singleReceipt=await read(singleResponse,"single photo job");
  const singleId=await jobSaveAndOpen(member,await jobReady(member,singleReceipt.jobId),"Single image");
  assert.equal(sql(`SELECT source_material->'files'->0->>'sha256' FROM workbench.assets WHERE id='${singleId}'`),crypto(photos[0].buffer));
  assert.equal(sql(`SELECT source_material->'files'->0->'mask'->>'sha256' FROM workbench.assets WHERE id='${singleId}'`),crypto(Buffer.from(singleMask.maskBase64,"base64")));

  await go(p,"/generate/image");
  const beforeMultiCalls=calls.filter(c=>c.path.endsWith("/job/create")).length;
  await p.getByTestId("media-mode-multi").click({timeout});
  const panel=p.locator(".multi-image-page");
  await panel.waitFor({timeout});
  await pickFile(p,panel.getByTestId("multi-photo-upload-area"),photos.slice(0,2));
  const select=panel.getByTestId("multi-photo-select");
  await select.nth(1).waitFor({timeout});
  // Visible multi-add, multi-file drop, carousel arrows and independent card deletion.
  await pickFile(p,panel.locator(".multi-photo-add-card button"),photos.slice(2,5));
  await select.nth(4).waitFor({timeout});
  await panel.getByTestId("multi-photo-rail").evaluate((el,parts)=>{
    const transfer=new DataTransfer();
    for(const photo of parts)transfer.items.add(new File([new Uint8Array(photo.bytes)],photo.name,{type:photo.mimeType}));
    el.dispatchEvent(new DragEvent("drop",{dataTransfer:transfer,bubbles:true,cancelable:true}));
  },photos.slice(5).map(f=>({name:f.name,mimeType:f.mimeType,bytes:[...f.buffer]})));
  await select.nth(7).waitFor({timeout});
  await p.setViewportSize({width:900,height:1000});
  const rail=panel.getByTestId("multi-photo-rail");
  await panel.getByTestId("multi-photo-scroll-right").click({timeout});
  await p.waitForFunction(()=>document.querySelector('[data-testid="multi-photo-rail"]')?.scrollLeft>0,undefined,{timeout});
  await shot(p,"multi-photo-carousel-scroll");
  await panel.getByTestId("multi-photo-scroll-left").click({timeout});
  await p.waitForFunction(()=>document.querySelector('[data-testid="multi-photo-rail"]')?.scrollLeft<=1,undefined,{timeout});
  await p.setViewportSize({width:1440,height:1000});
  for(let i=7;i>=2;i--){
    await panel.getByTestId("multi-photo-delete").nth(i).click({timeout});
    await p.waitForFunction(count=>document.querySelectorAll('[data-testid="multi-photo-select"]').length===count,i,{timeout});
  }
  assert.equal(await select.count(),2);
  assert.match(await select.nth(0).getAttribute("aria-label"),/angle-1/);
  assert.match(await select.nth(1).getAttribute("aria-label"),/angle-2/);
  record("Multi-photo carousel, multi-add/drop and independent unmarked card deletion");
  await panel.locator(".model-name-control input").fill(prefix+"-Multi");
  const submit=panel.locator(".generation-submit");
  assert.equal(await submit.isEnabled(),false);
  for(let i=0;i<2;i++){
    await select.nth(i).click({timeout});
    const annotate=panel.getByTestId("multi-photo-annotate");
    await annotate.press("Enter",{timeout});
    const response=post(p,"image/segment");
    await panel.getByRole("button",{name:"分割預覽",exact:true}).click({timeout});
    const mask=await read(response,"photo "+i+" segmentation");
    assert.equal(mask.width,64);assert.equal(mask.height,64);
    await panel.locator("canvas[role=img]").waitFor({timeout});
    const confirm=panel.getByTestId("multi-confirm-mask");
    assert.equal(await submit.isEnabled(),false);
    await confirm.click({timeout});
    assert.match(await select.nth(i).innerText(),/已確認/);
  }
  // Clear marks only affects the active photo. Reconfirm, then use the
  // same thumbnail delete plus add workflow to replace that photo.
  await select.nth(0).click({timeout});
  await panel.getByTestId("multi-photo-clear").click({timeout});
  await panel.getByTestId("multi-photo-clear-confirm").click({timeout});
  assert.equal(await submit.isEnabled(),false);
  assert.match(await select.nth(1).innerText(),/已確認/);
  await panel.getByTestId("multi-photo-annotate").press("Enter",{timeout});
  const remarkSegment=post(p,"image/segment");
  await panel.getByRole("button",{name:"分割預覽",exact:true}).click({timeout});
  await read(remarkSegment,"re-marked photo segmentation");
  await panel.getByTestId("multi-confirm-mask").click({timeout});
  await panel.getByTestId("multi-photo-delete").nth(0).click({timeout});
  await panel.getByTestId("multi-photo-delete-confirm").click({timeout});
  await p.waitForFunction(()=>document.querySelectorAll('[data-testid="multi-photo-select"]').length===1,undefined,{timeout});
  assert.match(await select.nth(0).innerText(),/已確認/);
  await pickFile(p,panel.locator(".multi-photo-add-card button"),photos[2]);
  await select.nth(1).waitFor({timeout});
  assert.match(await select.nth(0).innerText(),/已確認/);
  await select.nth(1).click({timeout});
  await panel.getByTestId("multi-photo-annotate").press("Enter",{timeout});
  const replacementSegment=post(p,"image/segment");
  await panel.getByRole("button",{name:"分割預覽",exact:true}).click({timeout});
  await read(replacementSegment,"replacement angle segmentation");
  await panel.getByTestId("multi-confirm-mask").click({timeout});
  await shot(p,"multi-confirmed-masks");
  assert.equal((await call(member,"job/list",{keyword:prefix+"-Multi",page:1,pageSize:9})).total,0);
  const multiResponse=post(p,"job/create");
  await submit.click({timeout});
  const multiReceipt=await read(multiResponse,"ordered multi-image submission");
  assert(multiReceipt.jobId);
  await p.waitForURL(/\/tasks(?:\?|$)/u,{timeout});
  const multiJob=await jobReady(member,multiReceipt.jobId);
  assert.equal((await call(member,"job/list",{keyword:prefix+"-Multi",page:1,pageSize:9})).total,1);
  assert.equal(calls.filter(c=>c.path.endsWith("/job/create")).length,beforeMultiCalls+1);
  const multiId=await jobSaveAndOpen(member,multiJob,"Multi-image");
  assert.equal(sql(`SELECT source_material->'files'->0->>'sha256' FROM workbench.assets WHERE id='${multiId}'`),crypto(photos[1].buffer));
  assert.equal(sql(`SELECT source_material->'files'->1->>'sha256' FROM workbench.assets WHERE id='${multiId}'`),crypto(photos[2].buffer));
  await call(member,"asset/download",{assetId:multiId,source:"workspace",expectedRevision:0},403);
  const viewToggle=p.getByTestId("view-picker-toggle");
  await viewToggle.click({timeout});
  for(const view of ["front","back","left","right","top","bottom","iso"]){
    await frameAfter(p,()=>p.locator('.stage-view-options [data-view="'+view+'"]').click({timeout}),rq=>rq.view===(view==="iso"?"orbit":view)&&rq.points.length===0);
    assert.equal(await viewToggle.getAttribute("aria-expanded"),"true");
    assert.equal(await p.locator('.stage-view-options [data-view="'+view+'"]').getAttribute("aria-pressed"),"true");
  }
  await shot(p,"persistent-camera-picker");
  await viewToggle.click({timeout});
  assert.equal(await viewToggle.getAttribute("aria-expanded"),"false");
  record("Persistent seven-view picker uses actual Render, closes only on toggle");
  // Single-model drag orbits/pans camera, never writes model pose.
  const initialImage=await hashFromDOM(p);
  const orbit=await frameAfter(p,()=>dragFromImage(p,45,17),rq=>rq.points.length===0);
  assert.equal(orbit.request.view,"orbit");
  assert.notEqual(orbit.hash,initialImage);
  const pan=await frameAfter(p,()=>dragFromImage(p,26,15,{button:"right"}),rq=>rq.points.length===0);
  assert.notDeepEqual(pan.request.centerMm,orbit.request.centerMm);
  assert.notEqual(pan.hash,orbit.hash);
  const zoom=await frameAfter(p,()=>p.getByRole("button",{name:"放大",exact:true}).click({timeout}),rq=>rq.points.length===0);
  assert(zoom.request.spanMm<pan.request.spanMm);
  const unzoom=await frameAfter(p,()=>p.getByRole("button",{name:"縮小",exact:true}).click({timeout}),rq=>rq.points.length===0);
  assert(unzoom.request.spanMm>zoom.request.spanMm);
  await frameAfter(p,()=>p.getByRole("button",{name:"還原 100%",exact:true}).click({timeout}),rq=>rq.points.length===0);
  record("Single-model orbit, pan, zoom in/out and reset trigger real raster changes without instance pose changes");

  await go(p,"/generate/image");
  await p.getByTestId("media-mode-video").click({timeout});
  const upload=post(p,"video/upload");
  await pickFile(p,p.getByTestId("media-upload"),{name:"fixture.mp4",mimeType:"video/mp4",buffer:actualVideo});
  await p.locator(".model-name-control input").fill(prefix+"-Video");
  const video=await read(upload,"automatic video upload");
  assert(video.frameCount>=16);
  await p.getByTestId("video-play-pause").click({timeout});
  await p.waitForTimeout(150);
  await p.getByTestId("video-play-pause").click({timeout});
  await p.locator('[data-markable="true"]').waitFor({timeout});
  const markerStage=p.locator(".generation-video-photo");
  await markerStage.click({timeout});
  await p.getByTestId("point-undo").click({timeout});
  assert.equal(await markerStage.locator("i").count(),0);
  await p.getByTestId("point-redo").click({timeout});
  assert.equal(await markerStage.locator("i").count(),1);
  const segment=post(p,"video/segment");
  await p.getByRole("button",{name:"分割預覽",exact:true}).click({timeout});
  const mask=await read(segment,"video segmentation");
  assert(Number.isInteger(mask.mask.frameIndex));
  await p.locator("canvas[role=img]").waitFor({timeout});
  await shot(p,"video-mask");
  assert.equal(await p.locator(".generation-submit").isEnabled(),false);
  const track=post(p,"video/propagate"), preview=post(p,"video/preview");
  await p.getByRole("button",{name:"追蹤影片",exact:true}).click({timeout});
  const propagation=await read(track,"video propagation");
  assert.equal(propagation.canGenerate,true);assert.equal(propagation.selected.length,16);
  const mp4=await preview;
  assert.match(mp4.headers()["content-type"],/^video\/mp4/);
  assert.equal((await mp4.body()).subarray(4,8).toString(),"ftyp");
  const player=p.getByTestId("masked-propagation-video");
  await player.waitFor({timeout});
  const played=await player.evaluate(async(v)=>{
    await v.play();await new Promise(r=>setTimeout(r,250));v.pause();
    return {time:v.currentTime,width:v.videoWidth,height:v.videoHeight};
  });
  assert(played.time>0&&played.width>0&&played.height>0);
  await player.scrollIntoViewIfNeeded();
  await shot(p,"video-actual-masked-playback");
  assert.equal((await call(member,"job/list",{keyword:prefix+"-Video",page:1,pageSize:9})).total,0);
  const videoResponse=post(p,"job/create");
  await p.locator(".generation-submit").click({timeout});
  const vReceipt=await read(videoResponse,"video confirmed submit");
  const vJob=await jobReady(member,vReceipt.jobId);
  assert.equal((await call(member,"job/list",{keyword:prefix+"-Video",page:1,pageSize:9})).total,1);
  const vId=await jobSaveAndOpen(member,vJob,"Video");
  assert.equal(sql(`SELECT jsonb_array_length(source_material->'files') FROM workbench.assets WHERE id='${vId}'`),"16");
  for(let i=0;i<16;i++){
    const frame=propagation.selected[i];
    assert.equal(sql(`SELECT source_material->'files'->${i}->>'sha256' FROM workbench.assets WHERE id='${vId}'`),crypto(Buffer.from(frame.imageBase64,"base64")));
    assert.equal(sql(`SELECT source_material->'files'->${i}->'mask'->>'sha256' FROM workbench.assets WHERE id='${vId}'`),crypto(Buffer.from(frame.maskBase64,"base64")));
  }
  assert.equal(sql(`SELECT input_payload->>'mediaContentType' FROM workbench.generation_jobs WHERE id='${vReceipt.jobId}'`),"application/zip");
  record("Video separation, verified mask and real MP4 playback before one callback job",{frames:video.frameCount,played});

  await go(p,"/generate/text");
  await p.locator(".model-name-control input").fill(prefix+"-Text");
  await p.locator(".generation-panel textarea").fill("Needs multi: Robot gripper with one actuated hinge, base dimension 100 mm");
  const answer=p.getByTestId("prompt-answer"),send=p.getByTestId("prompt-send");
  let conversation,history=[];
  async function textTurn(action,stage){
    const pending=post(p,"job/text-create");
    await action();
    const res=await pending,rq=res.request().postDataJSON(),data=await read(res,"prompt interview "+stage);
    assert.equal(data.stage,stage);assert.equal(data.passed,stage==="passed");
    if(conversation){assert.equal(rq.conversationId,conversation);assert.deepEqual(rq.messages.slice(0,-1),history);}
    else conversation=rq.conversationId;
    history=[...rq.messages];
    if(stage!=="passed"){assert(!data.job);history.push({role:"assistant",content:data.feedback});}
    return {rq,data};
  }
  await textTurn(()=>p.locator(".generation-submit").click(),"question");
  await textTurn(async()=>{await p.getByText("Revolute joint",{exact:false}).first().click();await send.click();},"question");
  await textTurn(async()=>{await p.getByText("Flexible surface",{exact:false}).first().click();await p.getByText("Adjustable opening",{exact:false}).first().click();await answer.fill("Cleanroom-compatible");await send.click();},"question");
  await textTurn(async()=>{await answer.fill("Flange diameter 80 mm");await send.click();},"confirm");
  assert.equal((await call(member,"job/list",{keyword:prefix+"-Text",page:1,pageSize:9})).total,0);
  await p.getByTestId("prompt-adjust").click();
  const confirmed=await textTurn(async()=>{await answer.fill("Keep the flange clear");await send.click();},"confirm");
  assert.match(confirmed.rq.messages.at(-1).content,/^n\n/u);
  await shot(p,"real-text-prompt-confirmation");
  // Current V2.4 explicitly separates the stateless checker verdict from
  // actual final generation submission, although both use text-create.
  const submitFinal=p.waitForResponse(r=>r.url().endsWith("/job/text-create")&&r.request().method()==="POST"&&typeof r.request().postDataJSON()?.prompt==="string",{timeout});
  const passed=await textTurn(()=>p.getByTestId("prompt-confirm").click(),"passed");
  assert.equal(passed.rq.messages.at(-1).content,"y");
  assert.equal(passed.data.feedback,"");assert(!passed.data.job);
  const finalResponse=await submitFinal, finalBody=finalResponse.request().postDataJSON();
  assert.equal(finalBody.prompt,confirmed.data.feedback);assert.deepEqual(finalBody.options,{format:"urdf"});
  assert(!("messages" in finalBody));assert(!("conversationId" in finalBody));
  const finalReceipt=await read(finalResponse,"actual final text generation submission");
  assert(finalReceipt.jobId);
  const textJob=await jobReady(member,finalReceipt.jobId);
  assert.equal((await call(member,"job/text-create",finalBody)).jobId,textJob.jobId);
  assert.equal((await call(member,"job/list",{keyword:prefix+"-Text",page:1,pageSize:9})).total,1);
  const textId=await jobSaveAndOpen(member,textJob,"Text");
  assert.equal(sql(`SELECT a.source_material->>'prompt'=j.input_payload->>'prompt' AND (a.source_material-ARRAY['type','prompt'])='{}'::jsonb FROM workbench.assets a JOIN workbench.job_execute_log e ON e.id=a.attempt_id JOIN workbench.generation_jobs j ON j.id=e.job_id WHERE a.id='${textId}'`),"t");
  record("Real multi-turn Text interview, custom/single/multi answers, revise/confirm, one URDF callback job and immutable final PG prompt");

  const retryInput={conversationId:randomUUID(),requestId:randomUUID(),name:prefix+"-Retry",messages:[{role:"user",content:"Synthetic fail once:"+prefix}],locale:"zh-TW"};
  const retryConfirm=await call(member,"job/text-create",retryInput);assert.equal(retryConfirm.stage,"confirm");
  const retryAccepted=await call(member,"job/text-create",{...retryInput,requestId:randomUUID(),messages:[...retryInput.messages,{role:"assistant",content:retryConfirm.feedback},{role:"user",content:"y"}]});
  assert.equal(retryAccepted.stage,"passed");assert(!retryAccepted.job);
  const retryJob=await call(member,"job/text-create",{requestId:randomUUID(),name:retryInput.name,prompt:retryConfirm.feedback,options:{format:"urdf"}});
  const failId=retryJob.jobId;let failed;
  for(let end=Date.now()+180000;Date.now()<end;){
    const status=await call(member,"job/detail",{jobId:failId});
    if(status.phase==="failed"){failed=status;break;}
    assert.notEqual(status.phase,"pending_review","synthetic provider fail-once must fail first attempt");
    await new Promise(r=>setTimeout(r,1000));
  }
  assert(failed?.canRetry);
  await go(p,"/tasks/"+failId);
  const retryButton=p.locator(".queue-status-modal .queue-retry-button");
  await retryButton.waitFor({timeout});
  const retryEvent=post(p,"job/retry");await retryButton.click({timeout});
  const rr=await retryEvent, retryBody=rr.request().postDataJSON(),retried=await read(rr,"actual queue retry");
  assert.equal(retried.jobId,failId);assert.equal(retried.attemptNo,2);
  assert.equal((await call(member,"job/retry",retryBody)).attemptNo,2);
  const retryReady=await jobReady(member,failId,2);
  assert.equal(sql(`SELECT count(*) FROM workbench.job_execute_log WHERE job_id='${failId}'`),"2");
  await go(p,"/tasks/"+retryReady.jobId);
  const discardButton=p.locator(".asset-six-modal button.stage-discard");await discardButton.click({timeout});
  await p.locator("dialog.queue-discard-modal [data-modal-cancel]").click({timeout});
  assert.equal((await call(member,"job/detail",{jobId:failId})).phase,"pending_review");
  await discardButton.click({timeout});await shot(p,"real-queue-discard-confirm");
  const discardEvent=post(p,"job/decide");await p.getByTestId("queue-discard-confirm").click({timeout});
  const discarded=await read(discardEvent,"actual retry result discard");assert.equal(discarded.state,"discarded");
  assert.equal(sql(`SELECT state FROM workbench.assets WHERE id='${discarded.assetId}'`),"discarded");
  record("Real provider fail-once, queue retry UI, same-job exact replay with two PG attempts, discard cancel/confirm and retained state");
  // Explicit task removal: a terminal discarded candidate disappears from the
  // real OAuth2 browser while durable IDs remain for callback fencing/GC.
  await go(p,"/tasks");
  const discardedRow=p.locator("tr").filter({hasText:prefix+"-Retry"});
  await discardedRow.locator(".task-center-danger-icon").click({timeout});
  await shot(p,"real-task-delete-confirm");
  const deletedEvent=post(p,"job/delete");
  await p.getByTestId("queue-task-action-confirm").click({timeout});
  assert.equal((await read(deletedEvent,"actual task delete")).deleted,true);
  await discardedRow.waitFor({state:"detached",timeout});
  assert.equal(sql(`SELECT is_deleted FROM workbench.generation_jobs WHERE id='${failId}'`),"t");
  assert.equal(sql(`SELECT count(*) FROM workbench.job_execute_log WHERE job_id='${failId}'`),"2");
  await call(member,"job/detail",{jobId:failId},404);
  // Paused admission makes cancellation deterministic without ever sending
  // work to the provider. Restore the isolated fixture's previous policy.
  const admission=sql("SELECT admission_open FROM workbench.job_runtime_config WHERE scope='text'");
  sql("UPDATE workbench.job_runtime_config SET admission_open=false WHERE scope='text'");
  try{
    const queued=await call(member,"job/text-create",{requestId:randomUUID(),name:prefix+"-Cancel",prompt:"Synthetic queued cancellation",options:{format:"urdf"}});
    await go(p,"/tasks");
    const cancelRow=p.locator("tr").filter({hasText:prefix+"-Cancel"});
    await cancelRow.locator(".task-center-danger-icon").click({timeout});
    await shot(p,"real-queue-cancel-confirm");
    const cancelledEvent=post(p,"job/cancel");
    await p.getByTestId("queue-task-action-confirm").click({timeout});
    assert.equal((await read(cancelledEvent,"actual queued cancellation")).cancelled,true);
    await cancelRow.getByText("已取消",{exact:true}).waitFor({timeout});
    assert.equal(sql(`SELECT (state='failed' AND execution_id IS NULL AND admitted_at IS NULL AND error_code='QUEUE_CANCELLED') FROM workbench.job_execute_log WHERE job_id='${queued.jobId}'`),"t");
    assert.equal((await call(member,"job/detail",{jobId:queued.jobId})).canRetry,false);
  }finally{
    sql("UPDATE workbench.job_runtime_config SET admission_open="+(admission==="t"?"true":"false")+" WHERE scope='text'");
  }
  record("Real OAuth2 task removal and ungranted queued cancellation, retained durable IDs, PG state verified");

  const ext=await importBox(member,true,prefix+"-Extended");
  const dimension=p.locator(".stage-assembly-editor .axes input").first();
  const originalDimension=Number(await dimension.inputValue());
  const scaled=await frameAfter(p,async()=>{await dimension.fill("220",{timeout});await dimension.press("Tab");},rq=>rq.scene.instances.some(x=>x.dimensionsMm?.[0]===220));
  const undo=p.getByRole("button",{name:"復原",exact:true}),redo=p.getByRole("button",{name:"重做",exact:true});
  await frameAfter(p,()=>undo.click({timeout}),rq=>rq.points.length===0&&rq.scene.instances.every(x=>x.dimensionsMm?.[0]!==220));
  assert.equal(Number(await dimension.inputValue()),originalDimension);
  const repeated=await frameAfter(p,()=>redo.click({timeout}),rq=>rq.scene.instances.some(x=>x.dimensionsMm?.[0]===220));
  assert.equal(repeated.hash,scaled.hash);
  const resized=post(p,"editor/save");
  await p.locator(".stage-editor-footer button").last().click({timeout});
  const resizedData=await read(resized,"FB_ngon logical scale save");
  assert.equal(resizedData.id,ext.id);
  await go(p,"/editor/models/"+ext.id);
  await p.locator('[data-frame-bitmap="composite"]').first().waitFor({timeout});
  await go(p,"/editor/new");
  for(const name of [prefix+"-Multi",prefix+"-Extended"]){
    await p.locator(".stage-assembly-editor aside button").filter({hasText:"SINGLE-"+name}).first().click({timeout});
    await p.getByRole("button",{name:"加入到場景",exact:true}).click({timeout});
    await p.locator('[data-frame-bitmap="composite"]').first().waitFor({timeout});
  }
  const name=p.locator(".stage-editor-footer input"),save=p.locator(".stage-editor-footer button").last();
  await name.fill("");
  const before=calls.filter(c=>c.path.endsWith("/editor/save")).length;
  await save.click({timeout});
  await p.locator("#stage-editor-name-issue").waitFor({timeout});
  assert.match(await p.locator("#stage-editor-name-issue").innerText(),/請填寫組裝名稱/);
  assert.equal(await name.getAttribute("aria-invalid"),"true");
  assert.equal(calls.filter(c=>c.path.endsWith("/editor/save")).length,before);
  await shot(p,"assembly-name-validation");
  await name.fill(prefix+"-Assembly");
  const assembly=post(p,"editor/save");
  await save.click({timeout});
  const assembled=await read(assembly,"extended GLB assembly save");
  const assemblyId=assembled.id||assembled.assetId;
  assert(assemblyId);
  await go(p,"/editor/assemblies/"+assemblyId);
  await p.locator('[data-frame-bitmap="composite"]').first().waitFor({timeout});
  await shot(p,"extended-glb-assembly-reopen");
  record("Actual imported FB_ngon GLB assembly save and reopen, explicit missing-name validation",{assetId:ext.id,assemblyId,multiId});

  // Select from actual scene list, then move and rotate during a real
  // render-backed edit. The layer moves locally during pointer drag and
  // the API is only called on release, not every mouse movement.
  const firstInstance=p.locator(".stage-scene-instance button").first();
  if(await firstInstance.getAttribute("aria-pressed")!=="true")
    await frameAfter(p,()=>firstInstance.click({timeout}),rq=>rq.selected===rq.scene.instances[0].id);
  await readyEditor(p);
  const outline=p.locator('[data-frame-layer="current"] [data-frame-bitmap="outline"]');
  await outline.waitFor({timeout});
  // Initial imported fixtures overlap at world origin. Move the smaller
  // selected rectangular model outside the 220mm cube first; otherwise a
  // valid rotation changes its outline but is completely occluded in PNG.
  const posX=p.locator("fieldset.stage-axis-fieldset").filter({hasText:"位置 · mm"}).locator("input").first();
  const arranged=await frameAfter(p,async()=>{await posX.fill("260");await posX.press("Tab");},
    rq=>rq.points.length===0&&rq.scene.instances.some(x=>x.positionMm[0]===260));
  const selectedId=arranged.request.scene.instances.find(x=>x.positionMm[0]===260).id;
  const selectedPos=rq=>rq.scene.instances.find(x=>x.id===selectedId).positionMm;
  const baseline=selectedPos(arranged.request);
  await p.getByRole("button",{name:"移動",exact:true}).click({timeout});
  const framesBeforeDrag=calls.filter(c=>c.path.endsWith("/editor/frame")).length;
  const moved=await frameAfter(p,()=>dragFromImage(p,40,20,{during:async()=>{
    assert(await currentMotion(p).isVisible(),"selected object moves in the Canvas2D raster overlay");
    assert.equal(calls.filter(c=>c.path.endsWith("/editor/frame")).length,framesBeforeDrag);
    await shot(p,"selection-layer-during-drag");
  }}),rq=>rq.points.length===0&&JSON.stringify(selectedPos(rq))!==JSON.stringify(baseline));
  assert.notEqual(moved.hash,arranged.hash);
  assert.equal(calls.filter(c=>c.path.endsWith("/editor/frame")).length,framesBeforeDrag+1,"exactly one Render request for release");
  await shot(p,"selection-layer-after-release");
  await frameAfter(p,()=>p.getByRole("button",{name:"復原",exact:true}).click({timeout}),
    rq=>rq.points.length===0&&JSON.stringify(selectedPos(rq))===JSON.stringify(baseline));
  const movedAgain=await frameAfter(p,()=>p.getByRole("button",{name:"重做",exact:true}).click({timeout}),
    rq=>rq.points.length===0&&JSON.stringify(selectedPos(rq))===JSON.stringify(selectedPos(moved.request)));
  assert.equal(movedAgain.hash,moved.hash);
  await p.getByRole("button",{name:"旋轉",exact:true}).click({timeout});
  const rotated=await frameAfter(p,()=>dragFromImage(p,32,18),
    rq=>rq.points.length===0&&rq.scene.instances.find(x=>x.id===selectedId).rotationDeg.some(n=>n!==0));
  assert.notEqual(rotated.hash,moved.hash);
  if(rotated.data.layerBase64&&moved.data.layerBase64)assert.notEqual(rotated.data.layerBase64,moved.data.layerBase64);
  await shot(p,"assembly-rotation");
  const saveAssembly=p.locator(".stage-editor-footer button").last();
  const countSaveBefore=calls.filter(c=>c.path.endsWith("/editor/save")).length;
  const changedSave=post(p,"editor/save");
  await saveAssembly.click({timeout});
  // Actual asynchronous save interlock, not a simulated busy response.
  assert.equal(await saveAssembly.isEnabled(),false);
  await shot(p,"actual-saving-interlock");
  const changed=await read(changedSave,"assembly edited save");
  assert.equal(changed.id,assemblyId);
  assert.equal(calls.filter(c=>c.path.endsWith("/editor/save")).length,countSaveBefore+1);
  record("Actual assembly selection-layer drag/release, move/rotate, undo/redo, and saving interlock",{assemblyId});
  // Duplicate name policy: create a new assembly, use the existing exact name,
  // and verify the real backend rejects the click rather than overwriting.
  await go(p,"/editor/new");
  await p.locator(".stage-assembly-editor aside button").filter({hasText:"SINGLE-"+prefix+"-Extended"}).first().click({timeout});
  await p.getByRole("button",{name:"加入到場景",exact:true}).click({timeout});
  await readyEditor(p);
  await p.locator(".stage-editor-footer input").fill(prefix+"-Assembly");
  const duplicate=post(p,"editor/save");
  await p.locator(".stage-editor-footer button").last().click({timeout});
  const duplicateJson=await (await duplicate).json();
  assert.equal(duplicateJson.code,409);
  await p.locator("#stage-editor-name-issue").waitFor({timeout});
  assert.equal(await p.locator(".stage-editor-footer input").getAttribute("aria-invalid"),"true");
  await shot(p,"duplicate-assembly-name-denied");
  record("Real duplicate-name save request rejected without overwrite");
  // Accept discard prompt on navigating away from this deliberate failed draft.
  p.once("dialog",dialog=>dialog.accept());

  const cube=await importBox(member,false,prefix+"-Cut");
  const picker=p.getByTestId("view-picker-toggle");
  await picker.click({timeout});
  await frameAfter(p,()=>p.locator('.stage-view-options [data-view="front"]').click({timeout}),rq=>rq.view==="front"&&rq.points.length===0);
  await picker.click();
  const ruler=p.getByRole("button",{name:"量測",exact:true}).first();
  await ruler.click({timeout});
  await p.locator(".stage-assembly-hit").hover({timeout});
  assert(await currentFrame(p).isVisible());
  assert.equal(await p.locator(".stage-assembly-hit").evaluate(el=>getComputedStyle(el).backgroundColor),"rgba(0, 0, 0, 0)");
  const b=await currentFrame(p).boundingBox();
  assert(b);
  const result=post(p,"editor/frame");
  await p.mouse.click(b.x+b.width*.47,b.y+b.height*.5);
  await p.mouse.click(b.x+b.width*.53,b.y+b.height*.5);
  const measurement=await read(result,"two-hit actual native measurement");
  assert(Number.isFinite(measurement.distanceMm)&&measurement.distanceMm>0);
  await p.locator(".stage-assembly-canvas output").waitFor({timeout});
  assert.match(await p.locator(".stage-assembly-canvas output").innerText(),/mm/);
  assert(await currentFrame(p).isVisible());
  await shot(p,"real-measure-and-hover-visible");
  await ruler.click({timeout});
  record("Two-hit native measure displays distance and keeps rendered model visible on hover");
  await p.getByRole("button",{name:"移除表面",exact:true}).click({timeout});
  const dialog=p.getByRole("dialog",{name:"移除表面"});
  await dialog.getByTestId("surface-cut-source-image").waitFor({timeout});
  const point=async (u,v)=>dialog.getByTestId("surface-cut-region").evaluate((el,[x,y])=>{
    const q=el.createSVGPoint();q.x=x*el.viewBox.baseVal.width;q.y=y*el.viewBox.baseVal.height;
    const r=q.matrixTransform(el.getScreenCTM());return [r.x,r.y];
  },[u,v]);
  const mark=async()=>{
    await p.mouse.move(...await point(.43,.43));await p.mouse.down();
    await p.mouse.move(...await point(.57,.57),{steps:8});await p.mouse.up();
  };
  const through=dialog.getByTestId("cut-through");
  await dialog.getByTestId("cut-tool-ellipse").click({timeout});
  await mark();
  if(await through.getAttribute("aria-pressed")==="true")await through.click();
  let cutPreviewPending=post(p,"editor/surface-cut-preview");
  await dialog.getByTestId("cut-preview").click({timeout});
  let cutPreviewResponse=await cutPreviewPending;
  assert.equal(cutPreviewResponse.request().postDataJSON().selection.shape,"ellipse");
  assert.equal(cutPreviewResponse.request().postDataJSON().through,false);
  const previewData=await read(cutPreviewResponse,"actual shallow ellipse cut preview");
  assert.notEqual(previewData.previewPng,previewData.sourcePreviewPng);
  await dialog.getByTestId("cut-apply").click({trial:true,timeout});
  await dialog.getByTestId("cut-before").click({timeout});
  assert.equal(await dialog.getByTestId("cut-apply").isEnabled(),false);
  await dialog.getByTestId("cut-after").click({timeout});
  await shot(p,"real-ellipse-cut-preview");
  await dialog.getByTestId("cut-tool-polygon").click({timeout});
  for(const vertex of [[.40,.40],[.60,.40],[.60,.48],[.50,.48],[.50,.60],[.40,.60]])
    await p.mouse.click(...await point(...vertex));
  await dialog.getByTestId("cut-poly-finish").click({timeout});
  if(await through.getAttribute("aria-pressed")!=="true")await through.click();
  cutPreviewPending=post(p,"editor/surface-cut-preview");
  await dialog.getByTestId("cut-preview").click({timeout});
  cutPreviewResponse=await cutPreviewPending;
  assert.equal(cutPreviewResponse.request().postDataJSON().selection.shape,"polygon");
  const polygon=await read(cutPreviewResponse,"actual irregular polygon cut preview");
  assert.notEqual(polygon.previewPng,polygon.sourcePreviewPng);
  await dialog.getByTestId("cut-apply").click({trial:true,timeout});
  await shot(p,"real-irregular-polygon-cut-preview");
  await dialog.getByRole("button",{name:"取消",exact:true}).click({timeout});
  await dialog.waitFor({state:"detached",timeout});
  assert.equal((await call(member,"asset/detail",{assetId:cube.id})).revision,cube.data.revision);
  // Reopen and commit rectangle, preserving the old revision until Apply.
  await p.getByRole("button",{name:"移除表面",exact:true}).click({timeout});
  await dialog.getByTestId("surface-cut-source-image").waitFor({timeout});
  await dialog.getByTestId("cut-tool-rectangle").click({timeout});
  await mark();
  if(await through.getAttribute("aria-pressed")!=="true")await through.click();
  cutPreviewPending=post(p,"editor/surface-cut-preview");
  await dialog.getByTestId("cut-preview").click({timeout});
  cutPreviewResponse=await cutPreviewPending;
  assert.equal(cutPreviewResponse.request().postDataJSON().selection.shape,"rectangle");
  const cutData=await read(cutPreviewResponse,"native rectangle cut preview");
  assert(cutData.previewId);
  assert.notEqual(cutData.previewPng,cutData.sourcePreviewPng);
  await dialog.getByTestId("cut-apply").click({trial:true,timeout});
  await shot(p,"real-surface-cut-preview");
  const apply=post(p,"editor/surface-cut-apply");
  await dialog.getByTestId("cut-apply").click({timeout});
  const updated=await read(apply,"native cut apply");
  assert.equal(updated.revision,cube.data.revision+1);
  await go(p,"/editor/models/"+cube.id);
  await p.locator('[data-frame-bitmap="composite"]').first().waitFor({timeout});
  record("Native imported GLB shallow ellipse and irregular polygon preview/cancel, rectangle apply, persisted revision and reopen",{assetId:cube.id,revision:updated.revision});
  const articulated=await importNative(member,articulatedZIP(),"robot.zip","application/zip",prefix+"-Joint");
  const slider=p.getByRole("slider",{name:"hinge"});
  await slider.waitFor({timeout});
  const beforeJoint=await hashFromDOM(p);
  const joint=await frameAfter(p,()=>slider.press("End",{timeout}),rq=>rq.scene.instances.some(x=>Math.abs(x.joints?.hinge||0)>.1));
  assert.notEqual(joint.hash,beforeJoint);
  await shot(p,"real-urdf-forward-kinematics");
  const persistJoint=post(p,"editor/save");
  await p.locator(".stage-editor-footer button").last().click({timeout});
  const jointSaved=await read(persistJoint,"URDF joint save");
  assert.equal(jointSaved.id,articulated.id);
  await go(p,"/editor/models/"+articulated.id);
  await slider.waitFor({timeout});
  assert(Math.abs(Number(await slider.inputValue()))>.1);
  record("Actual articulated URDF with GLB/STL joint slider, FK raster change, save and reopen",{assetId:articulated.id});

  // Real browser installation gates: verified attachment preview uses the same
  // scene / viewport as an ordinary frame. Only acknowledged preview is committed.
  // The fixture is a real native URDF with named flange, GLB visual & STL collision.
  await go(p,"/editor/new");
  const sceneButtons=()=>p.locator(".stage-scene-instance button[aria-pressed]");
  const mountStart=p.getByTestId("mount-start");
  const mountStatus=p.getByTestId("mount-status");
  const mountConfirm=p.getByTestId("mount-confirm");
  const mountCancel=p.getByTestId("mount-cancel");
  const addNative=async label=>{
    await p.locator(".stage-source-list button").filter({hasText:"SINGLE-"+label}).first().click({timeout});
    await p.getByRole("button",{name:"加入到場景",exact:true}).click({timeout});
    await readyEditor(p);
  };
  await addNative(prefix+"-Extended");
  assert.equal(await mountStart.count(),0,"GLB-only scene has no mount target");
  await shot(p,"mount-01-no-target");
  await addNative(prefix+"-Joint");
  await sceneButtons().first().click({timeout});
  await readyEditor(p);
  await mountStart.waitFor({timeout});
  await shot(p,"mount-02-ready");
  const baselineMount=await frameAfter(p,async()=>{
    const x=p.locator("fieldset.stage-axis-fieldset").filter({hasText:"位置 · mm"}).locator("input").first();
    await x.fill("340"); await x.press("Tab");
  },rq=>rq.scene.instances[0].positionMm[0]===340);
  const childId=baselineMount.request.scene.instances[0].id;
  const parentId=baselineMount.request.scene.instances[1].id;
  const mountedChild=rq=>rq.scene.instances.find(x=>x.id===childId);
  const isMounted=rq=>mountedChild(rq)?.parentId===parentId&&mountedChild(rq)?.linkId==="flange";
  const mountPreview=await frameAfter(p,()=>mountStart.click({timeout}),isMounted);
  assert.match(await p.getByTestId("mount-point").innerText(),/末端法蘭/);
  assert.match(await p.getByTestId("mount-target").innerText(),/Joint/);
  assert.deepEqual(mountedChild(mountPreview.request).positionMm,[0,0,0]);
  assert.deepEqual(mountedChild(mountPreview.request).rotationDeg,[0,0,0]);
  assert.notEqual(mountPreview.hash,baselineMount.hash);
  assert(mountPreview.data.selectedWorldPose);
  await shot(p,"mount-03-flange-preview");
  const cancelled=await frameAfter(p,()=>mountCancel.click({timeout}),rq=>!mountedChild(rq)?.parentId&&mountedChild(rq)?.positionMm[0]===340);
  assert.equal(cancelled.hash,baselineMount.hash,"cancel restores committed raster");
  await shot(p,"mount-04-cancelled");
  await frameAfter(p,()=>mountStart.click({timeout}),isMounted);
  await mountConfirm.click({timeout});
  await mountStatus.waitFor({timeout});
  assert.match(await mountStatus.innerText(),/已安裝/);
  await readyEditor(p);
  await shot(p,"mount-05-attached");
  await frameAfter(p,()=>sceneButtons().nth(1).click({timeout}),rq=>rq.selected===parentId&&isMounted(rq));
  const parentJoint=p.getByRole("slider",{name:"hinge"});
  const movedJoint=await frameAfter(p,()=>parentJoint.press("Home",{timeout}),rq=>rq.selected===parentId&&isMounted(rq)&&rq.scene.instances[1].joints.hinge<-.1);
  await shot(p,"mount-06-arm-joint-moved");
  const movedPose=await frameAfter(p,()=>sceneButtons().first().click({timeout}),rq=>rq.selected===childId&&isMounted(rq));
  const pose=movedPose.data.selectedWorldPose;
  assert(pose&&pose.positionMm.length===3&&pose.rotationDeg.length===3);
  assert.notDeepEqual(pose.positionMm,mountPreview.data.selectedWorldPose.positionMm,"child follows joint");
  const detachment=await frameAfter(p,()=>p.getByTestId("mount-detach").click({timeout}),rq=>!mountedChild(rq)?.parentId);
  const detached=mountedChild(detachment.request);
  for(let i=0;i<3;i++) {
    assert(Math.abs(detached.positionMm[i]-pose.positionMm[i])<1e-3);
    assert(Math.abs(detached.rotationDeg[i]-pose.rotationDeg[i])<1e-3);
  }
  await shot(p,"mount-07-detached-world-pose");
  await frameAfter(p,()=>p.getByRole("button",{name:"復原",exact:true}).click({timeout}),isMounted);
  await shot(p,"mount-08-undo-detach");
  await p.locator(".stage-editor-footer input").fill(prefix+"-Mounted");
  const mountSave=post(p,"editor/save");
  await p.locator(".stage-editor-footer button").last().click({timeout});
  const mountSaved=await read(mountSave,"mounted scene save");
  const mountedAssemblyId=mountSaved.id||mountSaved.assetId;
  assert(mountedAssemblyId);
  assert.equal(sql(`SELECT format='assembly_json' AND file_manifest->'model' IS NOT NULL AND jsonb_array_length(file_manifest->'dependencies')=2 FROM workbench.assets WHERE id='${mountedAssemblyId}'`),"t");
  const reopened=await call(member,"editor/open",{assetId:mountedAssemblyId,source:"workspace"});
  assert.equal(reopened.scene.instances.find(x=>x.id===childId).linkId,"flange");
  assert.equal(reopened.scene.instances.find(x=>x.id===childId).parentId,parentId);
  await go(p,"/editor/assemblies/"+mountedAssemblyId);
  await readyEditor(p);
  await sceneButtons().first().click({timeout});
  await readyEditor(p);
  assert.match(await mountStatus.innerText(),/已安裝/);
  await shot(p,"mount-09-saved-reopened");
  // Two real URDF instances make the target choice explicit. Use an unknown
  // semantic mount via advanced link selection; ordinary users see plain flange.
  await go(p,"/editor/new");
  await addNative(prefix+"-Extended");
  await addNative(prefix+"-Joint");
  await addNative(prefix+"-Joint");
  await sceneButtons().first().click({timeout});
  await readyEditor(p);
  await mountStart.click({timeout});
  const targets=p.getByTestId("mount-target");
  await targets.waitFor({timeout});
  assert.equal(await targets.evaluate(el=>el.tagName),"SELECT");
  const targetOptions=targets.locator("option");
  assert((await targetOptions.count())>=2);
  await shot(p,"mount-10-multiple-targets");
  const targetValue=await targetOptions.last().getAttribute("value");
  assert(targetValue);
  await targets.selectOption(targetValue,{timeout});
  await readyEditor(p);
  await p.getByTestId("mount-other").locator("summary").click({timeout});
  const manual=p.getByTestId("mount-custom-point");
  await manual.waitFor({timeout});
  await frameAfter(p,()=>manual.selectOption("arm",{timeout}),rq=>
    rq.scene.instances[0]?.parentId===targetValue&&rq.scene.instances[0]?.linkId==="arm");
  await shot(p,"mount-11-advanced-other-link");
  await mountConfirm.click({timeout});
  assert.match(await mountStatus.innerText(),/已安裝/);
  // Return to previous persisted scene: this unsaved scenario must not mutate it.
  p.once("dialog",dialog=>dialog.accept());
  await go(p,"/editor/assemblies/"+mountedAssemblyId);
  await readyEditor(p);
  const reopenedAgain=await call(member,"editor/open",{assetId:mountedAssemblyId,source:"workspace"});
  assert.equal(reopenedAgain.scene.instances.find(x=>x.id===childId).linkId,"flange");
  record("Native GLB-to-URDF flange preview/cancel/attach/FK/detach/undo/save/reopen, multi-target manual mount",{mountedAssemblyId,childId,parentId});

  // Use the actual workspace catalog action dialogs on a retained generated model.
  await go(p,"/models");
  const ownCard=p.locator(".library-result-list li").filter({hasText:prefix+"-Single"});
  await ownCard.waitFor({timeout});
  await ownCard.getByRole("button",{name:"重命名",exact:true}).click({timeout});
  const rename=p.locator("dialog.workspace-model-action-modal");
  await rename.locator("input").fill(prefix+"-Renamed");
  const renamePending=post(p,"asset/rename");
  await rename.getByRole("button",{name:"儲存",exact:true}).click({timeout});
  const renamed=await read(renamePending,"actual workspace rename");
  assert.equal(renamed.id,singleId);
  const renamedCard=p.locator(".library-result-list li").filter({hasText:prefix+"-Renamed"});
  await renamedCard.waitFor({timeout});
  await renamedCard.locator(".stage-card-delete").click({timeout});
  await p.locator("dialog.workspace-model-delete-modal").getByRole("button",{name:"取消",exact:true}).click({timeout});
  await renamedCard.locator(".stage-card-delete").click({timeout});
  const deleteOwn=post(p,"asset/delete");
  await p.getByTestId("workspace-asset-delete-confirm").click({timeout});
  assert.equal((await read(deleteOwn,"actual workspace soft-delete")).deleted,true);
  await renamedCard.waitFor({state:"detached",timeout});
  assert.equal(sql(`SELECT is_deleted AND file_manifest IS NOT NULL AND source_material IS NOT NULL FROM workbench.assets WHERE id='${singleId}'`),"t");
  record("Workspace rename, delete cancel/confirm and preserved actual soft-deleted model/source records");

  const ineligible=await login("local-fixture-ineligible@example.test");
  const noTeamContext=await call(ineligible,"access/context");
  assert.equal(noTeamContext.activeTeamId,null);assert.equal(noTeamContext.permissions.canRead,false);
  for(const path of ["/library","/editor/new","/generate/image","/generate/text","/tasks"]){
    await go(ineligible.page,path);
    await ineligible.page.getByTestId("workspace-eligibility-page").waitFor({timeout});
    assert.equal(await ineligible.page.getByTestId("workspace-rail-identity").count(),0);
  }
  await call(ineligible,"asset/list",{scope:"single",page:1,pageSize:9},403);
  await call(ineligible,"job/list",{page:1,pageSize:9},403);
  await shot(ineligible.page,"real-ineligible-standalone");
  const multiple=await login("local-fixture-multiteam@example.test");
  const multiContext=await call(multiple,"access/context");
  assert.equal(multiContext.activeTeamId,"local-oauth-team-a");
  assert.equal(multiContext.workspaces.length,2);
  const teamTrigger=multiple.page.getByTestId("workspace-team-trigger");
  await teamTrigger.click({timeout});
  assert.equal(await multiple.page.getByRole("option",{name:"Alpha Test Team"}).getAttribute("aria-selected"),"true");
  await multiple.page.getByRole("option",{name:"Zulu Test Team"}).click({timeout});
  await multiple.page.waitForFunction(()=>document.querySelector('[data-testid="workspace-team-trigger"]')?.getAttribute("data-workspace-id")==="local-oauth-team-z",undefined,{timeout});
  await shot(multiple.page,"real-multi-team-active");
  const cross=await multiple.ctx.request.post(new URL("/api/workbench/v1/asset/list",origin).href,{data:{scope:"single",page:1,pageSize:9},headers:{"X-Team-Id":who.activeTeamId},timeout});
  assert.equal((await cross.json()).code,403);
  record("Signed ineligible deep links/API denied; multi-team stable default/switch and cross-team data denied");

  // Genuine role boundary, without editing public production configuration.
  const admin=await login(adminEmail);
  const auth=await call(admin,"access/context");
  assert.equal(auth.isAdmin,true);
  const roster=await call(admin,"team/list",{keyword:"LOCAL-FIXTURE-MEMBER",page:1,pageSize:9});
  assert(roster.total>=1);
  const config=async (group,value)=>call(admin,"config/upsert",{group,key:prefix.toLowerCase()+"-"+group,value,requestId:randomUUID(),active:true,sortOrder:0});
  const vendor=await config("vendor",prefix+" Vendor"),category=await config("category",prefix+" Category");
  const raw=boxGLB();
  const form={name:prefix+"-Library",vendorId:vendor.id,categoryId:category.id,requestId:randomUUID(),mediaSha256:crypto(raw),
    file:{name:"library.glb",mimeType:"model/gltf-binary",buffer:raw}};
  const uploadLibrary=await admin.ctx.request.post(new URL("/api/workbench/v1/library/upload",origin).href,{multipart:form,timeout});
  const lib=await read(uploadLibrary,"administrator library GLB seed");
  const libraryId=lib.id||lib.assetId;assert(libraryId);
  const urdf=articulatedZIP();
  const robotResponse=await admin.ctx.request.post(new URL("/api/workbench/v1/library/upload",origin).href,{multipart:{
    name:prefix+"-Articulated",vendorId:vendor.id,categoryId:category.id,requestId:randomUUID(),mediaSha256:crypto(urdf),
    file:{name:"robot.zip",mimeType:"application/zip",buffer:urdf},
  },timeout});
  const robot=await read(robotResponse,"actual URDF ZIP with GLB visual and STL collision");
  await call(admin,"library/visibility",{assetId:robot.id,expectedRevision:robot.revision,requestId:randomUUID(),visible:true});
  await go(admin.page,"/library");
  const filters=admin.page.locator(".stage-library-visibility-filter input");
  await filters.first().check({timeout});
  const adminCard=admin.page.locator(".library-result-list li").filter({hasText:prefix+"-Library"});
  await adminCard.waitFor({timeout});
  assert.equal(await adminCard.locator(".stage-admin-download, button:has-text('下載')").count(),0);
  await adminCard.getByTestId("library-delete").waitFor({timeout});
  await call(admin,"library/visibility",{assetId:libraryId,expectedRevision:lib.revision,requestId:randomUUID(),visible:true});
  // DB-only external link edit, isolated container verified by Compose labels.
  assert.match(sql("UPDATE workbench.common_configs SET config_value=(SELECT jsonb_agg(CASE WHEN entry->>'key'='fanuc' THEN entry||jsonb_build_object('label','Fixture Resource Link','url','https://example.test/robot') ELSE entry END ORDER BY ord) FROM jsonb_array_elements(config_value) WITH ORDINALITY AS t(entry,ord)),updated_at=clock_timestamp() WHERE config_group='robot_library_link' AND config_key='links' RETURNING config_key"),/links/);
  await go(p,"/library");
  const card=p.locator(".library-result-list li").filter({hasText:prefix+"-Library"});
  await card.waitFor({timeout});
  assert.equal(await card.locator(".stage-admin-download").count(),0);
  assert.equal(await card.getByTestId("library-delete").count(),0);
  assert.equal(await p.locator(".stage-library-visibility-filter").count(),0);
  await call(member,"asset/list",{scope:"library",page:1,pageSize:9,includeUnlisted:true},403);
  const denied=await member.ctx.request.post(new URL("/api/workbench/v1/asset/download",origin).href,{data:{assetId:libraryId,source:"library",expectedRevision:lib.revision+1},timeout});
  assert.equal((await denied.json()).code,403);
  const directory=p.locator(".library-reference-directory");
  await directory.waitFor({timeout});
  assert(await directory.getByRole("link",{name:"Fixture Resource Link",exact:true}).isVisible());
  assert.equal(await p.getByRole("link",{name:"Fixture Resource Link",exact:true}).getAttribute("href"),"https://example.test/robot");
  await card.getByRole("button",{name:"檢視",exact:true}).click({timeout});
  const gallery=p.locator("dialog .six-gallery-view");
  await gallery.first().waitFor({timeout});assert.equal(await gallery.count(),7);assert.match(await gallery.first().getAttribute("aria-label"),/等角/);
  await shot(p,"library-member-iso");
  await go(p,"/library");
  const robotCard=p.locator(".library-result-list li").filter({hasText:prefix+"-Articulated"});
  await robotCard.getByRole("button",{name:"檢視",exact:true}).click({timeout});
  const robotGallery=p.locator("dialog .six-gallery-view");
  await robotGallery.first().waitFor({timeout});
  for(const tile of await robotGallery.all())await tile.click({trial:true,timeout});
  assert.equal(await robotGallery.count(),7);
  assert.match(await robotGallery.first().getAttribute("aria-label"),/等角/);
  await shot(p,"library-articulated-urdf-glb-stl");
  record("Actual imported articulated URDF with GLB visual and STL collision, browser seven rendered previews",{assetId:robot.id});
  await go(admin.page,"/library");
  const publishedAdmin=admin.page.locator(".library-result-list li").filter({hasText:prefix+"-Library"});
  await publishedAdmin.waitFor({timeout});
  assert.equal(await publishedAdmin.locator(".stage-admin-download, button:has-text('下載')").count(),0);
  // Retain explicit privileged API contract; no role has the browser UI action.
  const exported=await admin.ctx.request.post(new URL("/api/workbench/v1/asset/download",origin).href,{data:{assetId:libraryId,source:"library",expectedRevision:lib.revision+1},timeout});
  assert.match(exported.headers()["content-type"],/^application\/(zip|octet-stream)|^model\//u);
  assert((await exported.body()).length>0);
  await shot(admin.page,"library-admin-no-download-ui");
  await call(member,"library/delete",{assetId:libraryId,expectedRevision:lib.revision+1,requestId:randomUUID()},403);
  await publishedAdmin.getByTestId("library-delete").click({timeout});
  const deletion=post(admin.page,"library/delete");
  await admin.page.getByTestId("library-delete-confirm").click({timeout});
  const removed=await read(deletion,"administrator library soft delete");
  assert.equal(removed.deleted,true);
  record("Actual signed admin/member library controls, case-insensitive NT search, DB link read and ISO-first gallery");
  assert.equal(auth.priority,1);assert.equal(auth.isSuperAdmin,false);
  await call(admin,"role/list",{},403);
  const memberTeam=roster.items.find(r=>r.teamId===who.activeTeamId);assert(memberTeam);
  const teamRows=await call(admin,"team/list",{keyword:memberTeam.teamId,page:1,pageSize:9});
  assert.equal(teamRows.total,1);
  await go(admin.page,"/manage/teams");
  const toggle=admin.page.getByRole("switch",{name:"唯讀模式 "+memberTeam.teamName,exact:true});
  await toggle.waitFor({timeout});assert.equal(await toggle.getAttribute("aria-checked"),"false");
  const frozenEvent=post(admin.page,"team/set-readonly");await toggle.click({timeout});
  const frozen=await read(frozenEvent,"actual admin team read-only toggle");assert.equal(frozen.readOnly,true);
  assert.equal(sql(`SELECT read_only FROM workbench.team_workspaces WHERE team_id='${who.activeTeamId}'`),"t");
  await go(p,"/");await p.getByTestId("workspace-readonly-badge").waitFor({timeout});
  const readonly=await call(member,"access/context");assert.equal(readonly.permissions.canRead,true);assert.equal(readonly.permissions.canEdit,false);
  const previousRevision=sql(`SELECT revision FROM workbench.assets WHERE id='${multiId}'`);
  await call(member,"asset/rename",{assetId:multiId,expectedRevision:Number(previousRevision),requestId:randomUUID(),name:prefix+"-ReadOnly-Denied"},403);
  assert.equal(sql(`SELECT revision FROM workbench.assets WHERE id='${multiId}'`),previousRevision);
  const adminScope=await admin.ctx.request.post(new URL("/api/workbench/v1/access/context",origin).href,{data:{},headers:{"X-Team-Id":who.activeTeamId},timeout});
  assert.equal((await adminScope.json()).data.permissions.canEdit,true);
  await shot(p,"real-readonly-workbench");
  const unfreezeEvent=post(admin.page,"team/set-readonly");await toggle.click({timeout});
  assert.equal((await read(unfreezeEvent,"actual team restore")).readOnly,false);
  // Super-admin bootstrap is DBA-only by design; isolated fixture promotion
  // then exercises the real normal-admin grant/revoke management controls.
  sql("UPDATE workbench.user_roles SET priority=0 WHERE nt='local-fixture-admin'");
  await go(admin.page,"/manage/administrators");
  const superContext=await call(admin,"access/context");assert.equal(superContext.isSuperAdmin,true);
  const add=admin.page.locator(".management-page header .management-primary");
  await add.click({timeout});
  await admin.page.locator(".management-add input").fill("LOCAL-FIXTURE-MULTITEAM");
  const grant=post(admin.page,"role/create");await admin.page.locator(".management-add .management-primary").click({timeout});
  const granted=await read(grant,"actual super-admin role grant");assert.equal(granted.priority,1);
  assert.equal(sql("SELECT priority FROM workbench.user_roles WHERE nt='local-fixture-multiteam'"),"1");
  assert.equal((await call(multiple,"access/context")).isSuperAdmin,false);
  await call(multiple,"role/list",{},403);
  await shot(admin.page,"real-super-admin-role-management");
  const roles=await call(admin,"role/list",{});
  const superRole=roles.items.find(r=>r.priority===0);assert(superRole);
  await call(admin,"role/delete",{nt:superRole.nt,expectedCreatedAt:superRole.createdAt},403);
  await admin.page.getByRole("button",{name:"刪除 "+granted.nt,exact:true}).click({timeout});
  const revoke=post(admin.page,"role/delete");await admin.page.locator(".management-confirm .management-danger").click({timeout});
  assert.equal((await read(revoke,"actual super-admin role revoke")).deleted,true);
  assert.equal(sql("SELECT count(*) FROM workbench.user_roles WHERE nt='local-fixture-multiteam'"),"0");
  record("Actual signed normal admin/team readonly UI and persisted state, member denied with no revision mutation, admin bypass, super-admin grant/deny-self-delete/revoke");
  await Promise.all(bodyAudit);
  assert.deepEqual(evidence.errors,[]);
  assert.deepEqual(evidence.rawModelLeaks,[]);
  record("Ordinary browser receives only PNG render data/metadata (no raw GLB/URDF, signed object URLs or internal keys); explicit admin ZIP only");
  assert(calls.every(c=>!c.auth&&!c.internal));
  assert(calls.filter(c=>c.path.startsWith("/api/image2cad/v1/")).every(c=>c.public));
  assert(calls.filter(c=>c.path.startsWith("/api/workbench/v1/")).every(c=>!c.public));
  evidence.passed=true;
} catch(error){
  evidence.failure=String(error);
  if(currentPage)await shot(currentPage,"failure").catch(()=>{});
  throw error;
} finally {
  writeFileSync(path.join(evidenceDir,"report.json"),JSON.stringify(evidence,null,2));
  for(const ctx of contexts)await ctx.close();
  await browser.close();
}
