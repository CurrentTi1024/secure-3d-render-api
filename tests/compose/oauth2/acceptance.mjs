import assert from "node:assert/strict";
import path from "node:path";
import { createRequire } from "node:module";
import { readFileSync, mkdirSync } from "node:fs";
import { fileURLToPath } from "node:url";
const origin = process.env.WORKSHOP_OAUTH2_ORIGIN || "http://127.0.0.1:52980";
const evidenceDir=path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../../.local/oauth2-evidence");
mkdirSync(evidenceDir,{recursive:true});
const feDir = process.env.WORKSHOP_E2E_FRONTEND;
assert(feDir, "WORKSHOP_E2E_FRONTEND must point to the local frontend checkout");
const req = createRequire(path.resolve(feDir, "package.json"));
const { chromium } = req("playwright-core");
const config = readFileSync(path.join(path.dirname(fileURLToPath(import.meta.url)), "compose.oauth2.yaml"),"utf8");
const approvedUpstreams=[
  ...["image","video"].map(feature=>"http://image-fixture:8080/api/image2cad/v1/"+feature+"/"),
  ...["access","job","asset","editor","library","config","runtime","role"].map(feature=>"http://api:8000/api/workbench/v1/"+feature+"/"),
].sort();
const actualUpstreams=config.split(/\r?\n/).map(line=>line.trim()).filter(line=>line.startsWith("- --upstream=")&&line.includes("/api/")).map(line=>line.slice("- --upstream=".length)).sort();
assert.deepEqual(actualUpstreams,approvedUpstreams,"OAuth2 feature prefix contract drift");
const browser=await chromium.launch({channel:"chrome",headless:true,args:["--no-proxy-server"]});
try {
  const context=await browser.newContext({viewport:{width:1440,height:900}});
  // Deliberately invalid bearer. Only the real proxy may replace this with a signed Dex ID token.
  const poison="intentionally-invalid-browser-placeholder-not-a-jwt";
  // No injected client identity bridge: the real OAuth session must suffice.
  for(const route of ["/api/workbench/v1/access/context","/api/image2cad/v1/image/segment"]){
    const r=await context.request.post(origin+route,{data:{},headers:{"X-API-Key":"test-browser",Authorization:"Bearer "+poison},maxRedirects:0});
    assert.equal(r.status(),401,route+" must reject unauthenticated session");
  }
  console.log("PASS unauthenticated browser cannot use A or C even with browser key");
  const page=await context.newPage();
  await page.goto(origin+"/",{waitUntil:"domcontentloaded"});
  await page.screenshot({path:path.join(evidenceDir,"01-dex-login.png")});
  await page.locator('input[name="login"]').fill("local-fixture-member@example.test");
  await page.locator('input[name="password"]').fill("workshop-test-password");
  await page.locator('button[type="submit"]').click();
  await page.waitForURL(u=>u.pathname==="/dex/approval" || (u.origin===origin&&u.pathname==="/"),{timeout:30000});
  if(new URL(page.url()).pathname==="/dex/approval") await page.getByRole("button",{name:"Grant Access"}).click();
  await page.waitForURL(u=>u.origin===origin&&u.pathname==="/",{timeout:30000});
  const cookie=(await context.cookies()).find(c=>c.name==="_oauth2_proxy");
  assert(cookie?.httpOnly,"expected HttpOnly browser session cookie");
  console.log("PASS real Dex login, signed callback and HttpOnly OAuth2 Proxy session");
  const uiAccess=page.waitForResponse(r=>r.url().endsWith("/api/workbench/v1/access/context")&&r.request().method()==="POST",{timeout:30000});
  await page.reload({waitUntil:"domcontentloaded"});
  const ui=await uiAccess;
  assert.equal(ui.request().headers().authorization,undefined,"Browser must not send an Authorization token in proxy mode");
  assert.equal((await ui.json()).code,0);
  assert.equal(ui.headers()["x-auth-request-email"],"local-fixture-member@example.test");
  assert(ui.headers()["x-auth-request-user"] && ui.headers()["x-auth-request-user"]!=="local-fixture-member","Opaque Dex user ID must not be mistaken for NT");
  assert(!ui.headers()["authorization"] && !ui.headers()["x-auth-request-access-token"],"Tokens must not be exposed in response headers");
  assert.equal(await page.evaluate(()=>Boolean(window.workshopIdentity)),false);
  assert.equal(await page.getByTestId("fixture-identity-gate").count(),0);
  await page.screenshot({path:path.join(evidenceDir,"02-workshop-session.png")});
  const runtime=await context.request.get(origin+"/runtime-config.js");
  assert.equal(runtime.status(),200);
  const runtimeText=await runtime.text();
  assert(!runtimeText.includes("test-internal"),"Never expose internal API key in browser runtime");
  assert.match(runtimeText,/X-Auth-Request-User/i,"Real proxy opaque User ID configured as display ID only");
  console.log("PASS real frontend opens with OAuth cookie only, no fixture token prompt or client bearer, no internal key exposure");
  const access=await page.evaluate(async token=>{
    const r=await fetch("/api/workbench/v1/access/context",{method:"POST",headers:{"Content-Type":"application/json",Authorization:"Bearer "+token},body:"{}"});
    return {status:r.status,body:await r.json(),identity:{email:r.headers.get("x-auth-request-email"),userId:r.headers.get("x-auth-request-user"),authorization:r.headers.get("authorization"),accessToken:r.headers.get("x-auth-request-access-token")}};
  },poison);
  assert.equal(access.status,200);
  assert.equal(access.body.code,0,JSON.stringify(access.body));
  assert.match(access.body.data.activeWorkspaceId,/^[0-9a-f-]{36}$/);
  assert.equal(access.body.data.isAdmin,false);
  assert.equal(access.body.data.actorNt,"local-fixture-member");
  assert.match(await page.getByTestId("workspace-rail-identity").innerText(),/local-fixture-member/);
  assert.equal(access.identity.email,"local-fixture-member@example.test");
  assert(access.identity.userId && access.identity.userId!==access.body.data.actorNt);
  assert.equal(access.identity.authorization,null);assert.equal(access.identity.accessToken,null);
  console.log("PASS real proxy response displays standard Email and opaque User ID, context NT remains independently verified, no token response header");
  console.log("PASS OAuth2 Proxy injects genuine ID token; API validates JWT and maps non-admin team");
  await page.goto(origin+"/generate/text?lang=zh-TW",{waitUntil:"domcontentloaded"});
  const textName="OAuth-Text-"+Date.now();
  await page.locator(".model-name-control input").fill(textName);
  await page.locator(".generation-panel textarea").fill("Robot gripper with one actuated hinge, base dimension 100 mm");
  const textResponse=()=>page.waitForResponse(r=>r.url().endsWith("/api/workbench/v1/job/text-create")&&r.request().method()==="POST",{timeout:30000});
  const describing=textResponse();
  await page.locator(".generation-submit").click();
  const checked=await describing;
  assert.equal(checked.request().headers().authorization,undefined);
  const promptResult=await checked.json();
  assert.equal(promptResult.code,0,JSON.stringify(promptResult));assert.equal(promptResult.data.stage,"confirm");
  assert.equal(promptResult.data.passed,false);assert(!promptResult.data.job);
  await page.getByTestId("prompt-confirm").waitFor();
  await page.screenshot({path:path.join(evidenceDir,"03-text-prompt-confirm.png")});
  const accepting=textResponse();
  await page.getByTestId("prompt-confirm").click();
  const accepted=await accepting;
  assert.equal(accepted.request().headers().authorization,undefined);
  assert.equal(accepted.request().postDataJSON().messages.at(-1).content,"y");
  const acceptedBody=await accepted.json();assert.equal(acceptedBody.code,0,JSON.stringify(acceptedBody));
  assert.equal(acceptedBody.data.stage,"passed");assert(acceptedBody.data.job?.jobId);
  await page.waitForURL(/\/tasks(?:\?|$)/u,{timeout:30000});
  const listed=await page.evaluate(async keyword=>{
    const r=await fetch("/api/workbench/v1/job/list",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({page:1,pageSize:9,keyword})});
    return r.json();
  },textName);
  assert.equal(listed.code,0);assert.equal(listed.data.total,1);
  console.log("PASS real authenticated Text2CAD UI: describe -> confirm -> y creates exactly one task without browser Authorization");

  await page.goto(origin+"/generate/image?lang=zh-TW",{waitUntil:"domcontentloaded"});
  const pngData=await page.evaluate(()=>{const c=document.createElement("canvas");c.width=64;c.height=64;const g=c.getContext("2d");g.fillStyle="#e0e5ef";g.fillRect(0,0,64,64);g.fillStyle="#345b9a";g.fillRect(8,8,48,48);return c.toDataURL("image/png").split(",")[1]});
  await page.locator('input[type=file]').setInputFiles({name:"oauth-synthetic-machine.png",mimeType:"image/png",buffer:Buffer.from(pngData,"base64")});
  await page.locator(".generation-photo").click({timeout:30000});
  const uiMask=page.waitForResponse(r=>r.url().endsWith("/api/image2cad/v1/image/segment"),{timeout:30000});
  await page.locator(".generation-segment").click();
  const uiMaskResponse=await uiMask;
  assert.equal(uiMaskResponse.request().headers().authorization,undefined);
  assert.equal(uiMaskResponse.request().headers()["x-api-key"],"test-browser");
  const uiMaskBody=await uiMaskResponse.json();assert.equal(uiMaskBody.code,0,JSON.stringify(uiMaskBody));
  await page.screenshot({path:path.join(evidenceDir,"04-image-mask.png")});
  console.log("PASS real authenticated Image2CAD UI: upload, positive point, segment, rendered mask with browser key only");

  const segmented=await page.evaluate(async()=>{
    const c=document.createElement("canvas"); c.width=64;c.height=64;
    const g=c.getContext("2d");g.fillStyle="#abc";g.fillRect(0,0,64,64);g.fillStyle="#456";g.fillRect(10,10,40,40);
    const bytes=await new Promise(resolve=>c.toBlob(resolve,"image/png"));
    async function image(key){
      const form=new FormData(); form.append("requestId",crypto.randomUUID?.()??"10000000-1000-4000-8000-100000000000".replace(/[018]/g,c=>(Number(c)^crypto.getRandomValues(new Uint8Array(1))[0]&15>>Number(c)/4).toString(16)));
      form.append("points",JSON.stringify([{x:.5,y:.5,positive:true}]));
      form.append("file",bytes,"synthetic.png");
      const r=await fetch("/api/image2cad/v1/image/segment",{method:"POST",headers:{"X-API-Key":key},body:form});
      const type=r.headers.get("content-type")||"";
      return {status:r.status,body:type.includes("json")?await r.json():await r.text()};
    }
    return {ok:await image("test-browser"),wrong:await image("test-internal")};
  });
  assert.equal(segmented.ok.status,200);assert.equal(segmented.ok.body.code,0,JSON.stringify(segmented.ok));
  assert(segmented.wrong.status>=400||segmented.wrong.body.code!==0,"internal key must not authorize A");
  console.log("PASS authenticated A route directly accepts only browser key and returns mask");
  for(const route of ["/api/workbench/v1/internal/job-callback","/api/image2cad/v1/reconstruction/execute","/api/text2cad/v1/generation/execute","/api/render/v1/frame","/api/workbench/v1/system/ready","/api/workbench/v1/unapproved"]){
    const r=await context.request.post(origin+route,{data:{},headers:{"X-API-Key":"test-browser"},maxRedirects:0});
    assert([403,404,405].includes(r.status()),route+" must not reach private service ("+r.status()+")");
  }
  for(const route of ["/health/live","/health/ready"]){
    const r=await context.request.get(origin+route,{maxRedirects:0});
    assert.equal(r.status(),404,route+" must not reach private Workbench health service");
  }
  console.log("PASS signed browser session cannot reach private callback, execute or Render routes");
  await context.clearCookies();
  const logout=await context.request.post(origin+"/api/workbench/v1/access/context",{data:{},maxRedirects:0});
  assert.equal(logout.status(),401);
  console.log("PASS session removal revokes browser access");
  // Real signed identity without any roster membership; not a failed login.
  async function loginAs(email, existingContext) {
    const ctx=existingContext ?? await browser.newContext({viewport:{width:1440,height:900}});
    const p=await ctx.newPage();
    await p.goto(origin+"/",{waitUntil:"domcontentloaded"});
    await p.locator('input[name="login"]').fill(email);
    await p.locator('input[name="password"]').fill("workshop-test-password");
    await p.locator('button[type="submit"]').click();
    await p.waitForURL(u=>u.pathname==="/dex/approval" || (u.origin===origin&&u.pathname==="/"),{timeout:30000});
    if(new URL(p.url()).pathname==="/dex/approval") await p.getByRole("button",{name:"Grant Access"}).click();
    await p.waitForURL(u=>u.origin===origin&&u.pathname==="/",{timeout:30000});
    assert((await ctx.cookies()).some(c=>c.name==="_oauth2_proxy"&&c.httpOnly));
    return {ctx,p};
  }
  const {ctx:noTeam,p:blocked}=await loginAs("local-fixture-ineligible@example.test",context);
  try {
    const eligibility=blocked.getByTestId("workspace-eligibility-page");
    await eligibility.waitFor({timeout:30000});
    const ctxResponse=await noTeam.request.post(origin+"/api/workbench/v1/access/context",{data:{}});
    const principal=await ctxResponse.json();
    assert.equal(ctxResponse.status(),200);
    assert.equal(principal.code,0);
    assert.equal(principal.data.actorNt,"local-fixture-ineligible");
    assert.equal(principal.data.activeWorkspaceId,null);
    assert.deepEqual(principal.data.workspaces,[]);
    assert.deepEqual(principal.data.permissions,{canRead:false,canEdit:false,canSubmitRegistration:false});
    await blocked.screenshot({path:path.join(evidenceDir,"05-no-team-eligibility.png")});
    const legacy=await noTeam.request.get(origin+"/workshop-demo.html?demo=1",{maxRedirects:0});
    assert.equal(legacy.status(),302);
    assert.equal(legacy.headers().location,"/workshop-live-demo.html?demo=1","Legacy demo redirect must be relative to external proxy origin, not upstream port");
    for(const route of ["/library","/editor","/generate/image","/generate/text","/tasks","/workshop-live-demo.html?demo=1","/workshop-demo.html?demo=1"]) {
      await blocked.goto(origin+route,{waitUntil:"domcontentloaded"});
      await blocked.getByTestId("workspace-eligibility-page").waitFor({timeout:30000});
      assert.equal(await blocked.getByTestId("workspace-rail-identity").count(),0,route+" leaked app nav");
      if(route.startsWith("/workshop-demo.html")) {
        assert.equal(new URL(blocked.url()).pathname,"/workshop-live-demo.html");
        assert.equal(new URL(blocked.url()).search,"?demo=1");
      }
    }
    for(const route of ["asset/list","editor/open","job/list","library/reference"]){
      const res=await noTeam.request.post(origin+"/api/workbench/v1/"+route,{data:{}});
      assert.equal(res.status(),200,route+" must use business response");
      assert.equal((await res.json()).code,403,route+" must forbid no-team use");
    }
    console.log("PASS authenticated no-team user sees standalone eligibility page on every app/demo deep link, public scoped APIs deny");
  } finally { await noTeam.close(); }

  const {ctx:multi,p:teamPage}=await loginAs("local-fixture-multiteam@example.test");
  try {
    const response=await multi.request.post(origin+"/api/workbench/v1/access/context",{data:{}});
    const principal=await response.json();
    assert.equal(principal.code,0);assert.equal(principal.data.actorNt,"local-fixture-multiteam");
    const alpha=principal.data.workspaces.find(w=>w.teamName==="Alpha Test Team");
    const zulu=principal.data.workspaces.find(w=>w.teamName==="Zulu Test Team");
    assert(alpha&&zulu);
    assert.equal(principal.data.activeWorkspaceId,alpha.id,"stable first official team ID (Alpha even though Zulu imported first)");
    const trigger=teamPage.getByTestId("workspace-team-trigger");
    await trigger.waitFor({timeout:30000});
    assert.equal(await trigger.getAttribute("data-workspace-id"),alpha.id);
    assert.match(await teamPage.getByTestId("workspace-current-badge").innerText(),/Alpha Test Team/);
    await trigger.click();
    const alphaOption=teamPage.getByRole("option",{name:"Alpha Test Team"});
    assert.equal(await alphaOption.getAttribute("aria-selected"),"true");
    await teamPage.waitForFunction(()=>{const el=document.querySelector('[data-testid="workspace-team-popover"]');return el && Number(getComputedStyle(el).opacity)>=0.99 && el.getAnimations().every(a=>a.playState!=="running");});
    await teamPage.screenshot({path:path.join(evidenceDir,"06-multi-team-default.png")});
    await teamPage.getByRole("option",{name:"Zulu Test Team"}).click();
    await teamPage.waitForFunction(id=>document.querySelector('[data-testid="workspace-team-trigger"]')?.getAttribute("data-workspace-id")===id,zulu.id,{timeout:30000});
    assert.match(await teamPage.getByTestId("workspace-current-badge").innerText(),/Zulu Test Team/);
    await trigger.click();
    assert.equal(await teamPage.getByRole("option",{name:"Zulu Test Team"}).getAttribute("aria-selected"),"true");
    await teamPage.waitForFunction(()=>{const el=document.querySelector('[data-testid="workspace-team-popover"]');return el && Number(getComputedStyle(el).opacity)>=0.99 && el.getAnimations().every(a=>a.playState!=="running");});
    await teamPage.screenshot({path:path.join(evidenceDir,"07-multi-team-switched.png")});
    console.log("PASS authenticated multi-team selects stable first team, active marker and switch to second team agree");
  } finally { await multi.close(); }

} finally {
  await browser.close();
}

