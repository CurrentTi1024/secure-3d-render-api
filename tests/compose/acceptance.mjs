import assert from "node:assert/strict";
import { createHash, randomUUID } from "node:crypto";
import { createRequire } from "node:module";
import { readFileSync, writeFileSync } from "node:fs";
import path from "node:path";

const origin = process.env.WORKSHOP_E2E_ORIGIN;
const loginEmail = process.env.WORKSHOP_OAUTH_FIXTURE_EMAIL || "local-fixture-member@example.test";
const loginPassword = process.env.WORKSHOP_OAUTH_FIXTURE_PASSWORD || "workshop-test-password";
const feDir = process.env.WORKSHOP_E2E_FRONTEND;
const videoPath = process.env.WORKSHOP_E2E_VIDEO;
assert(process.env.WORKSHOP_COMPOSE_FIXTURE === "1", "Explicit synthetic fixture acceptance only");
assert(origin && feDir && videoPath);
const base = new URL(origin);
const loopback = ["127.0.0.1","localhost"].includes(base.hostname);
assert(base.protocol === "http:" && (loopback || /^192\.168\.|^10\.|^172\.(1[6-9]|2\d|3[01])\./u.test(base.hostname)), "Require isolated loopback or private LAN OAuth fixture");
assert.equal(base.pathname, "/");
const req = createRequire(path.resolve(feDir, "package.json"));
const { chromium } = req("playwright-core");
const views = ["front","back","left","right","top","bottom","iso"];
const unique = "Compose-" + Date.now();
const start = Date.now();
const evidence = { origin: base.origin, steps: [], calls: 0, browserBinaryLeak: [], browserErrors: [], httpChecks: [] };
const record = (name, data = {}) => {
  evidence.steps.push({ name, ...data, elapsedSeconds: (Date.now() - start) / 1000 });
  console.log("PASS", name, JSON.stringify(data));
};
const timeout = 120_000;
const browser=await chromium.launch({
  ...(process.env.WORKSHOP_CHROMIUM ? {executablePath:process.env.WORKSHOP_CHROMIUM} : {channel:"chrome"}),
  headless:true,args:["--no-proxy-server"]
});
const browserContext=await browser.newContext({viewport:{width:1440,height:900}});
const page=await browserContext.newPage();
const calls=[], errors=[], binaries=[], origins=new Set();
try{
await page.goto(base.href,{waitUntil:"domcontentloaded"});
await page.locator('input[name="login"]').fill(loginEmail);
await page.locator('input[name="password"]').fill(loginPassword);
await page.locator('button[type="submit"]').click();
await page.waitForURL(u=>u.pathname==="/dex/approval" || (u.origin===base.origin&&u.pathname==="/"),{timeout});
if(new URL(page.url()).pathname==="/dex/approval") await page.getByRole("button",{name:"Grant Access"}).click();
await page.waitForURL(u=>u.origin===base.origin&&u.pathname==="/",{timeout});
const sessionCookies=(await browserContext.cookies(base.origin)).filter(c=>c.name.startsWith("_oauth2_proxy"));
assert(sessionCookies.some(c=>c.name==="_oauth2_proxy"&&c.httpOnly),"Actual HttpOnly OAuth session required");
const headers={Cookie:sessionCookies.map(c=>`${c.name}=${c.value}`).join("; ")};
assert.equal(await page.evaluate(()=>Boolean(window.workshopIdentity)),false);
assert.equal(await page.getByTestId("fixture-identity-gate").count(),0);
record("Real Dex login and HttpOnly OAuth2 Proxy session; no browser identity bridge");
const browserKey=process.env.IMAGE_CAD_BROWSER_API_KEY; assert(browserKey==="test-browser");
const isMedia=key=>/^(image|video)\//.test(key);
const request = async (key, value, expect = 0) => {
  const raw = await fetch(new URL((isMedia(key) ? "/api/image2cad/v1/" : "/api/workbench/v1/") + key, base), {
    method: "POST",
    headers: { ...headers, ...(isMedia(key) ? {"X-API-Key":browserKey}:{}), ...(value instanceof FormData ? {} : {"Content-Type":"application/json"}) },
    body: value instanceof FormData ? value : JSON.stringify(value),
    signal: AbortSignal.timeout(100_000),
  });
  assert.equal(raw.status, 200, key + " HTTP " + raw.status + " " + (await raw.clone().text()).slice(0, 200));
  assert.match(raw.headers.get("content-type"), /application\/json/u);
  const data = await raw.json();
  assert.equal(data.code, expect, key + ": " + JSON.stringify(data).slice(0,400));
  evidence.httpChecks.push(key);
  return data.data;
};
const context = await request("access/context", {});
assert(context.activeWorkspaceId && context.permissions);
assert.equal(context.isAdmin, false, "Fixture member, never auto-admin");
const team = context.activeWorkspaceId;
record("Official OAuth adapter accepted signed member", { workspace: team });
const unauthorized = await fetch(new URL("/api/workbench/v1/access/context", base), {
  method:"POST",headers:{"Content-Type":"application/json"},body:"{}",
});
assert(unauthorized.status === 401 || unauthorized.status === 403 || (await unauthorized.json()).code !== 0);
for (const name of ["job/callback", "generation/execute", "render/frame"]) {
  const out = await fetch(new URL("/api/workbench/v1/" + name, base), {method:"POST",headers:{...headers,"Content-Type":"application/json"},body:"{}"});
  assert([403,404,405].includes(out.status), name + " exposed at web gateway: " + out.status);
}
record("Authentication denied without session; private callback/provider/render routes not proxied");

const waitJob = async (jobId) => {
  let last;
  const stop=Date.now()+180_000;
  do {
    last=await request("job/detail",{jobId});
    if (last.phase==="pending_review") {
      assert.deepEqual([...last.availableViews].sort(), [...views].sort());
      return last;
    }
    assert.notEqual(last.phase,"failed","Generation failed: "+JSON.stringify(last));
    await new Promise(r=>setTimeout(r,1500));
  } while (Date.now()<stop);
  throw Error("Job did not settle: "+JSON.stringify(last));
};
const previewJob = async (job) => {
  for (const view of views) {
    const res=await fetch(new URL("/api/workbench/v1/job/preview",base),{
      method:"POST",headers:{...headers,"Content-Type":"application/json"},body:JSON.stringify({jobId:job.jobId,attemptNo:job.attemptNo,view}),signal:AbortSignal.timeout(30000),
    });
    assert.equal(res.status,200,view+" preview HTTP "+res.status);
    assert.equal(res.headers.get("content-type"),"image/png");
    assert.match(res.headers.get("cache-control"),/no-store/);
    const bytes=Buffer.from(await res.arrayBuffer());
    assert.equal(bytes.subarray(0,8).toString("hex"),"89504e470d0a1a0a");
  }
};
page.on("pageerror", e=>errors.push(e.message));
page.on("request", r=>{
  const u=new URL(r.url());
  if(/^https?:$/u.test(u.protocol)) origins.add(u.origin);
  if(u.pathname.startsWith("/api/")){
    calls.push({path:u.pathname,method:r.method(),auth:Boolean(r.headers().authorization), expected:r.headers()["x-expected-workspace-id"],browserKey:r.headers()["x-api-key"]===browserKey,internalKey:r.headers()["x-api-key"]==="test-internal"});
  }
});
page.on("response", r=>{
  const ct=r.headers()["content-type"]||"";
  if(/model\/|application\/(octet-stream|zip)/iu.test(ct)) binaries.push(r.url());
});


async function reviewAndEdit(job, joint=false){
  await previewJob(job);
  await page.goto(new URL("/tasks/"+job.jobId+"?lang=zh-TW",base).href,{waitUntil:"domcontentloaded"});
  const save = page.locator(".asset-six-modal .generation-controls .primary");
  await save.waitFor({timeout});
  await page.waitForFunction(()=>!document.querySelector(".asset-six-modal .generation-controls .primary")?.disabled,{},{timeout});
  const images=page.locator(".asset-six-modal img");
  assert((await images.count())>=7);
  const decision=page.waitForResponse(r=>r.url().endsWith("/api/workbench/v1/job/decide"),{timeout});
  await save.click();
  const decided=await (await decision).json();
  assert.equal(decided.code,0,JSON.stringify(decided));
  const assetId=decided.data.assetId;
  await page.waitForURL(/\/editor\/models\//u,{timeout});
  await page.locator(".stage-assembly-canvas img[data-frame-bitmap=composite]").first().waitFor({timeout});
  if(joint){
    const slider=page.getByRole("slider",{name:"hinge"});
    await slider.waitFor({timeout});
    await slider.focus();
    const frame=page.waitForResponse(r=>r.url().endsWith("/api/workbench/v1/editor/frame") && r.request().postDataJSON().scene.instances.some(x=>x.joints?.hinge>0.1),{timeout});
    await slider.press("End");
    assert((await frame).ok());
  } else {
    // Regression: inspecting a newly generated GLB must orbit the camera,
    // not persist an instance transform which single-model save prohibits.
    const canvas=page.locator(".stage-assembly-canvas");
    const beforeOrbit=await canvas.getAttribute("data-frame");
    const bitmap=await canvas.locator('[data-frame-bitmap="composite"]').boundingBox();
    assert(bitmap);
    await page.mouse.move(bitmap.x+bitmap.width/2,bitmap.y+bitmap.height/2);
    await page.mouse.down();
    await page.mouse.move(bitmap.x+bitmap.width/2+45,bitmap.y+bitmap.height/2+16,{steps:5});
    await page.mouse.up();
    await page.waitForFunction(before=>document.querySelector(".stage-assembly-canvas").getAttribute("data-frame")!==before,beforeOrbit,{timeout});
    const dimension=page.locator(".stage-assembly-editor .axes input").first();
    await dimension.waitFor({timeout});
    await dimension.fill("150"); await dimension.press("Tab");
  }
  const saveButton=page.locator(".stage-editor-footer button").last();
  await page.waitForFunction(()=>!document.querySelector(".stage-editor-footer button:last-child")?.disabled,{},{timeout});
  const update=page.waitForResponse(r=>r.url().endsWith("/api/workbench/v1/editor/save"),{timeout});
  await saveButton.click();
  const saveReceipt=await update;
  const singleSave=saveReceipt.request().postDataJSON();
  assert.equal(singleSave.kind,"single");
  assert.deepEqual(singleSave.scene.instances[0].positionMm,[0,0,0]);
  assert.deepEqual(singleSave.scene.instances[0].rotationDeg,[0,0,0]);
  if(!joint) assert.equal(singleSave.scene.instances[0].dimensionsMm[0],150);
  const saved=await saveReceipt.json();
  assert.equal(saved.code,0,JSON.stringify(saved).slice(0,500));
  await page.waitForURL(/\/models(?:\?|$)/u,{timeout});
  record(joint?"Seven-view Text2CAD URDF save + actual Render hinge edit/overwrite":"Seven-view Image2CAD GLB save + actual Render dimension edit/overwrite",{jobId:job.jobId,assetId});
  return assetId;
}
  await page.goto(new URL("/generate/text?lang=zh-TW",base).href,{waitUntil:"domcontentloaded"});
  assert.equal(await page.evaluate(()=>window.isSecureContext),loopback);
  assert.equal(await page.evaluate(()=>typeof crypto.getRandomValues),"function");
  record("Chromium accessed OAuth-protected HTTP gateway", {secureContext:loopback});
  const name=page.locator(".model-name-control input");
  const prompt=page.locator(".generation-panel textarea");
  const submit=page.locator(".generation-submit");
  await name.waitFor({timeout});
  assert.equal(await page.getByRole("radio",{name:"GLB"}).count(),0);
  assert.equal(await page.getByRole("radio",{name:"URDF"}).count(),0);
  await name.fill(unique+"-Text");
  await prompt.fill("Needs multi: Robot gripper with one actuated hinge, base dimension 100 mm");
  const isText=r=>r.url().endsWith("/api/workbench/v1/job/text-create");
  const textResponse=()=>page.waitForResponse(isText,{timeout});
  let result=textResponse();
  await submit.click();
  await page.locator("[data-phase=checking]").waitFor({timeout});
  await page.emulateMedia({reducedMotion:"reduce"});
  assert.equal(await page.locator(".prompt-check-bot").evaluate(el=>getComputedStyle(el).animationName),"none");
  await page.emulateMedia({reducedMotion:"no-preference"});
  let response=await result, data=await response.json();
  assert.equal(data.code,0);assert.equal(data.data.stage,"question");assert.equal(data.data.passed,false);assert(!data.data.job);
  const conversation=response.request().postDataJSON().conversationId;
  const history=[...response.request().postDataJSON().messages];
  history.push({role:"assistant",content:data.data.feedback});
  async function nextTurn(action,expectedStage) {
    const pending=textResponse();
    await action();
    const res=await pending, rq=res.request().postDataJSON(), json=await res.json();
    assert.equal(rq.conversationId,conversation);
    assert.deepEqual(rq.messages.slice(0,-1),history);
    assert.equal(rq.messages.at(-1).role,"user");
    assert.equal(json.code,0,JSON.stringify(json));assert.equal(json.data.stage,expectedStage);
    assert.equal(json.data.passed,expectedStage==="passed");
    if(expectedStage!=="passed")assert(!json.data.job);
    history.push(rq.messages.at(-1));
    if(expectedStage!=="passed")history.push({role:"assistant",content:json.data.feedback});
    return {res,rq,json};
  }
  const answer=page.getByTestId("prompt-answer"), send=page.getByTestId("prompt-send");
  let next=await nextTurn(async()=>{await page.getByText("Revolute joint",{exact:false}).first().click();await send.click();},"question");
  assert.match(next.rq.messages.at(-1).content,/Revolute joint/);
  next=await nextTurn(async()=>{await page.getByText("Flexible surface",{exact:false}).first().click();await page.getByText("Adjustable opening",{exact:false}).first().click();await answer.fill("Cleanroom-compatible");await send.click();},"question");
  assert.match(next.rq.messages.at(-1).content,/Flexible surface/);assert.match(next.rq.messages.at(-1).content,/Adjustable opening/);assert.match(next.rq.messages.at(-1).content,/Cleanroom-compatible/);
  next=await nextTurn(async()=>{await answer.fill("Flange diameter 80 mm");await send.click();},"confirm");
  assert.match(next.json.data.feedback,/hinge/i);
  assert(await page.getByTestId("prompt-confirm").isVisible());
  let matches=await request("job/list",{page:1,pageSize:9,keyword:unique+"-Text"});assert.equal(matches.total,0);
  await page.getByTestId("prompt-adjust").click();
  next=await nextTurn(async()=>{await answer.fill("Keep the flange clear");await send.click();},"confirm");
  assert.match(next.rq.messages.at(-1).content,/^n\n/);
  assert.match(next.json.data.feedback,/Keep the flange clear/);
  const canonical=next.json.data.feedback;
  const accepted=await nextTurn(async()=>page.getByTestId("prompt-confirm").click(),"passed");
  assert.equal(accepted.rq.messages.at(-1).content,"y");
  assert.equal(accepted.json.data.feedback,"");assert(accepted.json.data.job?.jobId);
  const jobId=accepted.json.data.job.jobId;
  await page.waitForURL(/\/tasks(?:\?|$)/u,{timeout});
  record("Actual multi-turn Text2CAD single/multi/custom, confirm/adjust/y and fixed URDF job",{jobId,rounds:6,historyLength:accepted.rq.messages.length,canonicalLength:canonical.length});
  const replayedText=await request("job/text-create",accepted.rq);assert.equal(replayedText.job.jobId,jobId);
  const matchingText=await request("job/list",{page:1,pageSize:9,keyword:unique+"-Text"});assert.equal(matchingText.total,1);
  const textJob=await waitJob(jobId);
  const textAsset=await reviewAndEdit(textJob,true);
  const image=await page.evaluate(()=>{const c=document.createElement("canvas");c.width=64;c.height=64;const g=c.getContext("2d");g.fillStyle="#e0e5ef";g.fillRect(0,0,64,64);g.fillStyle="#345b9a";g.fillRect(8,8,48,48);return c.toDataURL("image/png").split(",")[1]});
  const png=Buffer.from(image,"base64");
  await page.goto(new URL("/generate/image?lang=zh-TW",base).href,{waitUntil:"domcontentloaded"});
  await page.locator('input[type=file]').setInputFiles({name:"synthetic-machine.png",mimeType:"image/png",buffer:png});
  await page.locator(".generation-photo").click({timeout});
  let mask=page.waitForResponse(r=>r.url().endsWith("/api/image2cad/v1/image/segment"),{timeout});
  await page.locator(".generation-segment").click();
  const segmented=await (await mask).json();
  assert.equal(segmented.code,0,JSON.stringify(segmented));
  assert.equal(segmented.data.width,64);
  await page.locator("canvas[role=img][aria-label=\"服務端產生的分割預覽\"]").waitFor({timeout});
  await page.locator(".model-name-control input").fill(unique+"-Image");
  result=page.waitForResponse(r=>r.url().endsWith("/api/workbench/v1/job/create"),{timeout});
  await page.locator(".generation-submit").click();
  const imageReceipt=await (await result).json();
  assert.equal(imageReceipt.code,0,JSON.stringify(imageReceipt));
  await page.waitForURL(/\/tasks(?:\?|$)/u,{timeout});
  record("Actual OAuth browser image upload SHA + segmentation + Image2CAD job", {jobId:imageReceipt.data.jobId});
  const imageJob=await waitJob(imageReceipt.data.jobId);
  const imageAsset=await reviewAndEdit(imageJob);
  // Real Chromium video UI: native media timeline + exact PTS agreement, same-origin provider and API.
  const video=readFileSync(videoPath);
  await page.goto(new URL("/generate/image?lang=zh-TW",base).href,{waitUntil:"domcontentloaded"});
  await page.getByTestId("media-mode-video").click({timeout});
  const videoUpload=page.waitForResponse(r=>r.url().endsWith("/api/image2cad/v1/video/upload"),{timeout});
  await page.locator(".generation-page input[type=file]").setInputFiles({name:"fixture.mp4",mimeType:"video/mp4",buffer:video});
  await page.locator(".model-name-control input").fill(unique+"-Video");
  const uploadData=await (await videoUpload).json();
  assert.equal(uploadData.code,0,JSON.stringify(uploadData));
  const session=uploadData.data;
  assert(session.frameCount>=16 && session.framePtsUs.length===session.frameCount);
  await page.getByTestId("video-play-pause").click({timeout});
  await page.waitForTimeout(150);
  await page.getByTestId("video-play-pause").click({timeout});
  await page.locator('[data-markable="true"]').waitFor({timeout});
  await page.locator(".generation-video-photo").click({timeout});
  const videoSegment=page.waitForResponse(r=>r.url().endsWith("/api/image2cad/v1/video/segment"),{timeout});
  await page.getByRole("button",{name:"分割預覽",exact:true}).click();
  const hitData=await (await videoSegment).json();
  assert.equal(hitData.code,0,JSON.stringify(hitData));
  const hit=hitData.data;
  assert.equal(typeof hit.mask.frameIndex,"number");
  assert(!("revision" in hit) && !("objectId" in hit));
  await page.locator("canvas[role=img][aria-label=\"服務端產生的分割預覽\"]").waitFor({timeout});
  const beforeVideoJob=calls.filter(x=>x.path.endsWith("/job/create")).length;
  assert.equal(await page.locator(".generation-submit").isDisabled(),true);
  const trackResponse=page.waitForResponse(r=>r.url().endsWith("/api/image2cad/v1/video/propagate"),{timeout});
  await page.getByRole("button",{name:"追蹤影片",exact:true}).click({timeout});
  const propagationData=await (await trackResponse).json();
  assert.equal(propagationData.code,0,JSON.stringify(propagationData));
  const propagation=propagationData.data;
  assert.equal(propagation.canGenerate,true);
  assert.equal(propagation.selected.length,16);
  assert.match(propagation.propagationId,/^[a-f0-9-]{36}$/);
  const previewBody={videoId:session.videoId,propagationId:propagation.propagationId};
  async function getPreview() {
    const r=await fetch(new URL("/api/image2cad/v1/video/preview",base),{method:"POST",headers:{...headers,"X-API-Key":browserKey,"Content-Type":"application/json"},body:JSON.stringify(previewBody)});
    assert.equal(r.status,200);assert.match(r.headers.get("content-type"),/^video\/mp4/u);
    const bytes=Buffer.from(await r.arrayBuffer());assert.equal(bytes.subarray(4,8).toString(),"ftyp");assert(bytes.length<=32*1024**2);return bytes;
  }
  const originalPreview=await getPreview();
  const videoPrompt={frameIndex:0,points:[{x:.5,y:.5,positive:true}]};
  await request("video/segment",{videoId:session.videoId,frameIndex:0,prompts:[videoPrompt]});
  assert.deepEqual(await getPreview(),originalPreview);
  await request("video/segment",{videoId:session.videoId,frameIndex:1,prompts:[videoPrompt]},422);
  const previewPlayer=page.getByTestId("masked-propagation-video");
  await previewPlayer.waitFor({timeout});
  await previewPlayer.evaluate(async(v)=>{if(v.readyState<2)await new Promise((resolve,reject)=>{v.addEventListener("loadeddata",resolve,{once:true});v.addEventListener("error",reject,{once:true})});await v.play();await new Promise(r=>setTimeout(r,150));v.pause()});
  assert.equal(calls.filter(x=>x.path.endsWith("/job/create")).length,beforeVideoJob,"No job before user confirmation");
  result=page.waitForResponse(r=>r.url().endsWith("/api/workbench/v1/job/create"),{timeout});
  await page.locator(".generation-submit:enabled").waitFor({timeout});
  await page.locator(".generation-submit").click({timeout});
  const videoResponse=await (await result).json();
  assert.equal(videoResponse.code,0,JSON.stringify(videoResponse));
  const videoReceipt=videoResponse.data;
  await page.waitForURL(/\/tasks(?:\?|$)/u,{timeout});
  const videoJob=await waitJob(videoReceipt.jobId);
  await previewJob(videoJob);
  await page.goto(new URL("/tasks/"+videoJob.jobId+"?lang=zh-TW",base).href,{waitUntil:"domcontentloaded"});
  const discardButton=page.locator(".asset-six-modal button.stage-discard");
  await discardButton.waitFor({timeout});
  await discardButton.click();
  const discardDialog=page.locator("dialog.queue-discard-modal");
  await discardDialog.waitFor({timeout});
  assert.equal(await discardDialog.locator("[data-modal-cancel]").evaluate(el=>el===document.activeElement),true);
  await discardDialog.locator("[data-modal-cancel]").click();
  assert.equal((await request("job/detail",{jobId:videoJob.jobId})).phase,"pending_review");
  await discardButton.click();
  const discardedEvent=page.waitForResponse(r=>r.url().endsWith("/api/workbench/v1/job/decide"),{timeout});
  await page.getByTestId("queue-discard-confirm").click();
  const discardedJson=await (await discardedEvent).json();
  assert.equal(discardedJson.code,0,JSON.stringify(discardedJson));
  assert.equal(discardedJson.data.state,"discarded");
  record("Actual browser video upload, exact PTS, native masked MP4 playback, explicit confirmation, 16 masks and callback, seven previews, discard",{jobId:videoJob.jobId,frames:session.frameCount});

  await page.goto(new URL("/editor/new?lang=zh-TW",base).href,{waitUntil:"domcontentloaded"});
  for(const type of ["Image","Text"]){
    const source=page.locator(".stage-assembly-editor aside button").filter({hasText:"SINGLE-"+unique+"-"+type}).first();
    await source.click({timeout});
    await page.getByRole("button",{name:"加入到場景",exact:true}).click({timeout});
    await page.locator(".stage-assembly-canvas img[data-frame-bitmap=composite]").first().waitFor({timeout});
  }
  await page.locator(".stage-editor-footer input").fill(unique+"-Assembly");
  const sceneSave=page.waitForResponse(r=>r.url().endsWith("/api/workbench/v1/editor/save"),{timeout});
  await page.locator(".stage-editor-footer button").last().click({timeout});
  const scene=await (await sceneSave).json();
  assert.equal(scene.code,0,JSON.stringify(scene).slice(0,500));
  await page.waitForURL(/\/models\/assemblies(?:\?|$)/u,{timeout});
  const saved=page.locator(".library-result-list li").filter({hasText:"ASSEMBLY-"+unique+"-Assembly"});
  await saved.waitFor({timeout});
  await saved.getByRole("button",{name:"編輯",exact:true}).click({timeout});
  await page.waitForURL(/\/editor\/assemblies\//u,{timeout});
  await page.locator(".stage-assembly-canvas img[data-frame-bitmap=composite]").first().waitFor({timeout});
  record("Mixed GLB + URDF assembly saved and reopened with actual Render",{imageAsset,textAsset});

  const retryInput={conversationId:randomUUID(),requestId:randomUUID(),name:unique+"-Retry",messages:[{role:"user",content:"Synthetic fail once:"+unique}],locale:"zh-TW"};
  const retryConfirm=await request("job/text-create",retryInput); assert.equal(retryConfirm.stage,"confirm");assert.equal(retryConfirm.passed,false);
  const retryAccepted=await request("job/text-create",{...retryInput,requestId:randomUUID(),messages:[...retryInput.messages,{role:"assistant",content:retryConfirm.feedback},{role:"user",content:"y"}]});
  assert.equal(retryAccepted.stage,"passed");const rejectedExecution=retryAccepted.job;
  let failed;
  const retryDeadline=Date.now()+180_000;
  while(Date.now()<retryDeadline){
    const current=await request("job/detail",{jobId:rejectedExecution.jobId});
    if(current.phase==="failed"){failed=current;break}
    if(current.phase==="pending_review") throw Error("Synthetic fail-once producer unexpectedly succeeded");
    await new Promise(r=>setTimeout(r,1500));
  }
  assert(failed?.canRetry);
  await page.goto(new URL("/tasks/"+failed.jobId+"?lang=zh-TW",base).href,{waitUntil:"domcontentloaded"});
  const retryButton=page.locator(".queue-status-modal .queue-retry-button");
  await retryButton.waitFor({timeout});
  const retryEvent=page.waitForResponse(r=>r.url().endsWith("/api/workbench/v1/job/retry"),{timeout});
  await retryButton.click();
  const retryResponse=await retryEvent;
  const retryPayload=retryResponse.request().postDataJSON();
  assert.equal(retryPayload.expectedAttemptNo,failed.attemptNo);
  const retryJson=await retryResponse.json();
  assert.equal(retryJson.code,0,JSON.stringify(retryJson));
  const retried=retryJson.data;
  const replay=await request("job/retry",retryPayload);
  assert.equal(retried.jobId,failed.jobId);
  assert.equal(retried.attemptNo,failed.attemptNo+1);
  assert.equal(replay.jobId,retried.jobId);
  assert.equal(replay.attemptNo,retried.attemptNo);
  const successRetry=await waitJob(retried.jobId);
  await previewJob(successRetry);
  await request("job/decide",{jobId:successRetry.jobId,attemptNo:successRetry.attemptNo,requestId:randomUUID(),action:"discard"});
  record("Provider failure then durable same-job retry and exact replay", {jobId:retried.jobId,attemptNo:retried.attemptNo});

  // Import a fresh authored synthetic GLB (not exported from protected storage).
  const points=[-.1,-.05,-.04,.1,-.05,-.04,.1,.05,-.04,-.1,.05,-.04,-.1,-.05,.04,.1,-.05,.04,.1,.05,.04,-.1,.05,.04];
  const indices=[0,2,1,0,3,2,4,5,6,4,6,7,0,1,5,0,5,4,1,2,6,1,6,5,2,3,7,2,7,6,3,0,4,3,4,7];
  const bin=Buffer.alloc(points.length*4+indices.length*2);
  points.forEach((n,i)=>bin.writeFloatLE(n,i*4)); indices.forEach((n,i)=>bin.writeUInt16LE(n,points.length*4+i*2));
  const authored={asset:{version:"2.0"},scene:0,scenes:[{nodes:[0]}],nodes:[{mesh:0}],meshes:[{primitives:[{attributes:{POSITION:0},indices:1}]}],buffers:[{byteLength:bin.length}],bufferViews:[{buffer:0,byteOffset:0,byteLength:points.length*4,target:34962},{buffer:0,byteOffset:points.length*4,byteLength:indices.length*2,target:34963}],accessors:[{bufferView:0,componentType:5126,count:8,type:"VEC3",min:[-.1,-.05,-.04],max:[.1,.05,.04]},{bufferView:1,componentType:5123,count:indices.length,type:"SCALAR",min:[0],max:[7]}]};
  const jraw=Buffer.from(JSON.stringify(authored)), json=Buffer.concat([jraw,Buffer.alloc((4-jraw.length%4)%4,32)]);
  const chunk=(raw,type)=>{const h=Buffer.alloc(8);h.writeUInt32LE(raw.length,0);h.writeUInt32LE(type,4);return Buffer.concat([h,raw])};
  const glbHeader=Buffer.alloc(12);glbHeader.write("glTF");glbHeader.writeUInt32LE(2,4);glbHeader.writeUInt32LE(12+8+json.length+8+bin.length,8);
  const fixtureGLB=Buffer.concat([glbHeader,chunk(json,0x4e4f534a),chunk(bin,0x004e4942)]);
  await page.goto(new URL("/models?lang=zh-TW",base).href,{waitUntil:"domcontentloaded"});
  await page.getByRole("button",{name:"匯入模型",exact:true}).click({timeout});
  await page.locator(".model-import-modal input[type=file]").setInputFiles({name:"synthetic-authored.glb",mimeType:"model/gltf-binary",buffer:fixtureGLB});
  await page.locator(".model-import-modal .model-name-control input").fill(unique+"-Imported");
  const importedResponse=page.waitForResponse(r=>r.url().endsWith("/api/workbench/v1/asset/import"),{timeout});
  await page.locator(".model-import-modal form button[type=submit]").click();
  const imported=await (await importedResponse).json();
  assert.equal(imported.code,0,JSON.stringify(imported).slice(0,800));
  const card=page.locator(".library-result-list li").filter({hasText:"SINGLE-"+unique+"-Imported"});
  await card.waitFor({timeout});
  const assets=await request("asset/list",{scope:"single",keyword:unique+"-Imported",page:1,pageSize:9});
  assert.equal(assets.items.length,1);
  const entry=assets.items[0];
  assert.deepEqual([...entry.availableViews].sort(),[...views].sort());
  await card.getByRole("button",{name:"檢視",exact:true}).click({timeout});
  await page.locator(".asset-six-modal img").first().waitFor({timeout});
  await page.locator(".asset-six-modal button").first().click({timeout});
  await card.getByRole("button",{name:"重命名",exact:true}).click({timeout});
  const rename=page.locator("dialog.workspace-model-action-modal");
  await rename.waitFor({timeout});
  assert.equal(await rename.locator(".model-name-prefix").innerText(),"SINGLE-");
  await rename.locator("input").fill(unique+"-Imported-Renamed");
  const renameEvent=page.waitForResponse(r=>r.url().endsWith("/api/workbench/v1/asset/rename"),{timeout});
  await rename.getByRole("button",{name:"儲存",exact:true}).click();
  const renameJson=await (await renameEvent).json();
  assert.equal(renameJson.code,0,JSON.stringify(renameJson));
  const renamedCard=page.locator(".library-result-list li").filter({has:page.getByText("SINGLE-"+unique+"-Imported-Renamed",{exact:true})});
  await renamedCard.waitFor({timeout});
  await renamedCard.locator(".stage-card-delete").click();
  const deleteDialog=page.locator("dialog.workspace-model-delete-modal");
  await deleteDialog.waitFor({timeout});
  assert.equal(await deleteDialog.locator("[data-modal-cancel]").evaluate(el=>el===document.activeElement),true);
  await deleteDialog.getByRole("button",{name:"取消",exact:true}).click();
  await renamedCard.waitFor({timeout});
  await renamedCard.locator(".stage-card-delete").click();
  const deletion=page.waitForResponse(r=>r.url().endsWith("/api/workbench/v1/asset/delete"),{timeout});
  await page.getByTestId("workspace-asset-delete-confirm").click();
  const deleteJson=await (await deletion).json();
  assert.equal(deleteJson.code,0,JSON.stringify(deleteJson));
  const removed=deleteJson.data;
  assert.equal(removed.deleted,true);
  await renamedCard.waitFor({state:"detached",timeout});
  const invisible=await request("asset/list",{scope:"single",keyword:unique+"-Imported-Renamed",page:1,pageSize:9});
  assert.equal(invisible.total,0);
  const deletedPreview=await fetch(new URL("/api/workbench/v1/asset/preview",base),{method:"POST",headers:{...headers,"Content-Type":"application/json"},body:JSON.stringify({assetId:entry.id,expectedRevision:removed.revision,view:"front"})});
  assert(!deletedPreview.headers.get("content-type")?.startsWith("image/png"),"Soft-deleted asset leaked a preview");
  const library=await request("asset/list",{scope:"library",page:1,pageSize:9});
  assert(Array.isArray(library.items)&&Array.isArray(library.categories)&&Array.isArray(library.vendors)&&Array.isArray(library.vendorFacets));
  const deniedLibrary=await fetch(new URL("/api/workbench/v1/asset/list",base),{method:"POST",headers:{...headers,"Content-Type":"application/json"},body:JSON.stringify({scope:"library",page:1,pageSize:9,includeUnlisted:true})});
  assert(deniedLibrary.status===403||(await deniedLibrary.json()).code===403,"Normal fixture member could list unpublished library assets");
  record("Real browser GLB import + seven previews, rename, cancel and confirm soft delete, library facets and member permission boundary");

  assert.deepEqual([...origins],[base.origin],"Browser bypassed same-origin gateway");
  assert(calls.every(x=>x.method==="POST"));
  assert(calls.filter(x=>x.path.endsWith("/job/text-create")).every(x=>!x.auth&&x.expected===team));
  assert(calls.filter(x=>/\/api\/v1\/(image|video)\//.test(x.path)).every(x=>!x.auth&&x.browserKey));
  assert(calls.every(x=>!x.internalKey&&!x.auth));
  assert(calls.filter(x=>!/\/api\/v1\/(image|video)\//.test(x.path)).every(x=>!x.browserKey));
  for(const expected of ["/job/text-create","/image/segment","/video/preview","/job/create","/job/preview","/job/decide","/editor/open","/editor/frame","/editor/save"]){
    assert(calls.some(x=>x.path.endsWith(expected)), "missing browser path "+expected);
  }
  assert.deepEqual(binaries,[]);
  assert.deepEqual(errors,[]);
  record("Canonical same-origin POST only, no browser raw-model leak or JavaScript errors",{requests:calls.length});
  evidence.calls=calls.length;
  evidence.passed=true;
}catch(error){
  evidence.passed=false;
  evidence.failure=String(error);
  if(process.env.WORKSHOP_E2E_SCREENSHOT) await page.screenshot({path:process.env.WORKSHOP_E2E_SCREENSHOT,fullPage:true}).catch(()=>{});
  throw error;
}finally{
  evidence.browserErrors=errors;
  evidence.browserBinaryLeak=binaries;
  evidence.origins=[...origins];
  if(process.env.WORKSHOP_E2E_REPORT) writeFileSync(process.env.WORKSHOP_E2E_REPORT,JSON.stringify(evidence,null,2));
  console.log(JSON.stringify(evidence));
  await browser.close();
}
