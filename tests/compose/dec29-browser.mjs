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
const evidence={passed:false, steps:[], requests:0, errors:[]};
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
async function shot(page,name){await page.screenshot({path:path.join(evidenceDir,name+".png")});}
async function jobReady(session,jobId){
  const end=Date.now()+180_000;
  let job;
  while(Date.now()<end){
    job=await call(session,"job/detail",{jobId});
    if(job.phase==="pending_review"){
      assert.deepEqual(job.availableViews,viewOrder);
      assert.equal(job.attemptNo,1);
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
<link name="tool"><visual><geometry><mesh filename="visual/arm.glb" scale=".5 .5 .5"/></geometry></visual></link>
<joint name="hinge" type="revolute"><parent link="base"/><child link="arm"/><origin xyz="0 0 .24"/><axis xyz="0 1 0"/><limit lower="-1" upper="1" effort="10" velocity="1"/></joint>
<joint name="tool_mount" type="fixed"><parent link="arm"/><child link="tool"/><origin xyz="0 0 .20"/></joint></robot>"""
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
async function importBox(session,extension,name){
  const p=session.page;
  await go(p,"/models");
  await p.getByRole("button",{name:"匯入模型",exact:true}).click({timeout});
  const modal=p.locator(".model-import-modal");
  await modal.locator("input[type=file]").setInputFiles({name:name+".glb",mimeType:"model/gltf-binary",buffer:boxGLB(extension)});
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

try{
  const member=await login(memberEmail),p=member.page;
  const who=await call(member,"access/context");
  assert.equal(who.actorNt,"local-fixture-member");
  assert.equal(who.isAdmin,false);
  assert(who.activeTeamId&&who.permissions.canEdit);
  assert.equal(who.features.multiImageGeneration,true);
  assert.equal(who.features.surfaceCut,true);
  assert.deepEqual(who.mediaLimits,{imageMaxBytes:10000000,videoMaxBytes:200000000,videoMaxSeconds:180});
  assert.equal(who.features.multiImageMaxBytes,80000000);
  record("Signed OAuth session and real roster/capability lookup");

  const calls=[];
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
    assert.equal(await p.getByRole("button",{name:"準備影片",exact:true}).isEnabled(),false);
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
    return ["#385fac","#aa6231","#407e53"].map(color=>{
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
  await read(singleSegment,"single photo segmentation");
  await p.locator("canvas[role=img]").waitFor({timeout});
  await p.locator(".model-name-control input").fill(prefix+"-Single");
  const singleResponse=post(p,"job/create");
  await p.locator(".generation-submit").click({timeout});
  const singleReceipt=await read(singleResponse,"single photo job");
  await jobSaveAndOpen(member,await jobReady(member,singleReceipt.jobId),"Single image");

  await go(p,"/generate/image");
  const beforeMultiCalls=calls.filter(c=>c.path.endsWith("/job/create")).length;
  await p.getByTestId("media-mode-multi").click({timeout});
  const panel=p.locator(".multi-image-page");
  await panel.waitFor({timeout});
  await pickFile(p,panel.locator(".multi-image-toolbar .generation-controls button").first(),photos.slice(0,2));
  const select=panel.getByTestId("multi-photo-select");
  await select.nth(1).waitFor({timeout});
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
  // Per-photo edit is independent: replacing/re-marking an earlier angle
  // invalidates just that approval, never the other angle.
  await select.nth(0).click({timeout});
  await panel.getByTestId("multi-photo-remark").click({timeout});
  assert.equal(await submit.isEnabled(),false);
  assert.match(await select.nth(1).innerText(),/已確認/);
  await pickFile(p,panel.getByRole("button",{name:"替換照片",exact:true}),photos[2]);
  assert.match(await select.nth(1).innerText(),/已確認/);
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
  const viewToggle=p.getByTestId("view-picker-toggle");
  await viewToggle.click({timeout});
  for(const view of ["front","left"]){
    const response=p.waitForResponse(r=>r.url().endsWith("/editor/frame")&&r.request().method()==="POST"&&r.request().postDataJSON().view===view,{timeout});
    await p.locator('.stage-view-options [data-view="'+view+'"]').click({timeout});
    const frameResponse=await response;
    const frame=await read(frameResponse,"real "+view+" frame");
    const requested=frameResponse.request().postDataJSON().viewport;
    const image=Buffer.from(frame.imageBase64,"base64");
    assert.deepEqual([image.readUInt32BE(16),image.readUInt32BE(20)],requested);
    assert.equal(await viewToggle.getAttribute("aria-expanded"),"true");
    assert.equal(await p.locator('.stage-view-options [data-view="'+view+'"]').getAttribute("aria-pressed"),"true");
  }
  await shot(p,"persistent-camera-picker");
  await viewToggle.click({timeout});
  assert.equal(await viewToggle.getAttribute("aria-expanded"),"false");
  record("Persistent camera menu switches twice using actual Render, closes only on toggle");

  await go(p,"/generate/image");
  await p.getByTestId("media-mode-video").click({timeout});
  await pickFile(p,p.getByTestId("media-upload"),{name:"fixture.mp4",mimeType:"video/mp4",buffer:actualVideo});
  await p.locator(".model-name-control input").fill(prefix+"-Video");
  const upload=post(p,"video/upload");
  await p.getByRole("button",{name:"準備影片",exact:true}).click({timeout});
  const video=await read(upload,"video upload");
  assert(video.frameCount>=16);
  const original=p.locator("video").first();
  await original.evaluate(async(v)=>{await v.play();await new Promise(r=>setTimeout(r,150));v.pause();});
  await p.getByRole("button",{name:"截取當前幀",exact:true}).click({timeout});
  await p.locator(".generation-photo").click({timeout});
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
  await shot(p,"video-actual-masked-playback");
  assert.equal((await call(member,"job/list",{keyword:prefix+"-Video",page:1,pageSize:9})).total,0);
  const videoResponse=post(p,"job/create");
  await p.locator(".generation-submit").click({timeout});
  const vReceipt=await read(videoResponse,"video confirmed submit");
  const vJob=await jobReady(member,vReceipt.jobId);
  assert.equal((await call(member,"job/list",{keyword:prefix+"-Video",page:1,pageSize:9})).total,1);
  await jobSaveAndOpen(member,vJob,"Video");
  record("Video separation, verified mask and real MP4 playback before one callback job",{frames:video.frameCount,played});

  const ext=await importBox(member,true,prefix+"-Extended");
  const dimension=p.locator(".stage-assembly-editor .axes input").first();
  await dimension.fill("220",{timeout});await dimension.press("Tab");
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

  const cube=await importBox(member,false,prefix+"-Cut");
  await p.getByRole("button",{name:"移除表面",exact:true}).click({timeout});
  const dialog=p.getByRole("dialog",{name:"移除表面"});
  await dialog.getByTestId("surface-cut-source-image").waitFor({timeout});
  const point=async (u,v)=>dialog.getByTestId("surface-cut-region").evaluate((el,[x,y])=>{
    const q=el.createSVGPoint();q.x=x*el.viewBox.baseVal.width;q.y=y*el.viewBox.baseVal.height;
    const r=q.matrixTransform(el.getScreenCTM());return [r.x,r.y];
  },[u,v]);
  await p.mouse.move(...await point(.43,.43));await p.mouse.down();await p.mouse.move(...await point(.57,.57),{steps:8});await p.mouse.up();
  const through=dialog.getByTestId("cut-through");
  if(await through.getAttribute("aria-pressed")!=="true")await through.click();
  const cutPreview=post(p,"editor/surface-cut-preview");
  await dialog.getByTestId("cut-preview").click({timeout});
  const cutData=await read(cutPreview,"native cut preview");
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
  record("Native imported GLB surface-cut preview, apply, persisted revision and reopen",{assetId:cube.id,revision:updated.revision});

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
  await adminCard.locator(".stage-admin-download button").waitFor({timeout});
  await adminCard.getByTestId("library-delete").waitFor({timeout});
  await call(admin,"library/visibility",{assetId:libraryId,expectedRevision:lib.revision,requestId:randomUUID(),visible:true});
  // DB-only external link edit, isolated container verified by Compose labels.
  assert.match(sql("UPDATE workbench.common_configs SET config_value=jsonb_build_object('label','Fixture Resource Link','url','https://example.test/robot'),updated_at=clock_timestamp() WHERE config_group='robot_library_link' AND config_key='fanuc' RETURNING config_key"),/fanuc/);
  await go(p,"/library");
  const card=p.locator(".library-result-list li").filter({hasText:prefix+"-Library"});
  await card.waitFor({timeout});
  assert.equal(await card.locator(".stage-admin-download").count(),0);
  assert.equal(await card.getByTestId("library-delete").count(),0);
  assert.equal(await p.locator(".stage-library-visibility-filter").count(),0);
  await call(member,"asset/list",{scope:"library",page:1,pageSize:9,includeUnlisted:true},403);
  const denied=await member.ctx.request.post(new URL("/api/workbench/v1/asset/download",origin).href,{data:{assetId:libraryId,source:"library",expectedRevision:lib.revision+1},timeout});
  assert.equal((await denied.json()).code,403);
  const directory=p.locator(".library-reference-directory summary");
  await directory.click({timeout});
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
  const downloadResponse=post(admin.page,"asset/download");
  const downloadEvent=admin.page.waitForEvent("download",{timeout});
  await publishedAdmin.locator(".stage-admin-download button").click({timeout});
  const exported=await downloadResponse;
  assert.match(exported.headers()["content-type"],/^application\/(zip|octet-stream)|^model\//u);
  assert((await exported.body()).length>0);
  const downloaded=await downloadEvent;
  assert(await downloaded.suggestedFilename());
  await shot(admin.page,"library-admin-download");
  await call(member,"library/delete",{assetId:libraryId,expectedRevision:lib.revision+1,requestId:randomUUID()},403);
  await publishedAdmin.getByTestId("library-delete").click({timeout});
  const deletion=post(admin.page,"library/delete");
  await admin.page.getByTestId("library-delete-confirm").click({timeout});
  const removed=await read(deletion,"administrator library soft delete");
  assert.equal(removed.deleted,true);
  record("Actual signed admin/member library controls, case-insensitive NT search, DB link read and ISO-first gallery");
  assert.deepEqual(evidence.errors,[]);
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
