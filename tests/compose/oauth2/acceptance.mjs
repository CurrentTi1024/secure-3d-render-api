import assert from "node:assert/strict";
import path from "node:path";
import { createRequire } from "node:module";
import { readFileSync, mkdirSync } from "node:fs";
import { fileURLToPath } from "node:url";
const origin = "http://127.0.0.1:52980";
const evidenceDir=path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../../.local/oauth2-evidence");
mkdirSync(evidenceDir,{recursive:true});
const feDir = process.env.WORKSHOP_E2E_FRONTEND;
assert(feDir, "WORKSHOP_E2E_FRONTEND must point to the local frontend checkout");
const req = createRequire(path.resolve(feDir, "package.json"));
const { chromium } = req("playwright-core");
const routes = readFileSync(path.join(feDir, "src/shared/public-api-routes.ts"),"utf8");
const config = readFileSync(path.join(path.dirname(fileURLToPath(import.meta.url)), "compose.oauth2.yaml"),"utf8");
for (const [name,target] of [["imageRoutes","image-fixture:8080"],["platformRoutes","api:8000"]]) {
  const block = routes.match(new RegExp("export const "+name+" = \\[([\\s\\S]*?)\\] as const"))[1];
  const expected=[...block.matchAll(/"([^"]+)"/g)].map(m=>m[1]).sort();
  const actual=[...config.matchAll(new RegExp("--upstream=http://"+target+"/api/v1/([^\\r\\n]+)","g"))].map(m=>m[1]).sort();
  assert.deepEqual(actual,expected,name+" contract drift");
}
console.log("PASS route inventory matches frontend canonical routes exactly");
const browser=await chromium.launch({channel:"chrome",headless:true,args:["--no-proxy-server"]});
try {
  const context=await browser.newContext({viewport:{width:1440,height:900}});
  // Deliberately invalid bearer. Only the real proxy may replace this with a signed Dex ID token.
  const poison="intentionally-invalid-browser-placeholder-not-a-jwt";
  // No injected client identity bridge: the real OAuth session must suffice.
  for(const route of ["access/context","image/segment"]){
    const r=await context.request.post(origin+"/api/v1/"+route,{data:{},headers:{"X-API-Key":"test-browser",Authorization:"Bearer "+poison},maxRedirects:0});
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
  const uiAccess=page.waitForResponse(r=>r.url().endsWith("/api/v1/access/context")&&r.request().method()==="POST",{timeout:30000});
  await page.reload({waitUntil:"domcontentloaded"});
  const ui=await uiAccess;
  assert.equal(ui.request().headers().authorization,undefined,"Browser must not send an Authorization token in proxy mode");
  assert.equal((await ui.json()).code,0);
  assert.equal(await page.evaluate(()=>Boolean(window.workshopIdentity)),false);
  assert.equal(await page.getByTestId("fixture-identity-gate").count(),0);
  await page.screenshot({path:path.join(evidenceDir,"02-workshop-session.png")});
  const runtime=await context.request.get(origin+"/runtime-config.js");
  assert.equal(runtime.status(),200);
  assert(!(await runtime.text()).includes("test-internal"),"Never expose internal API key in browser runtime");
  console.log("PASS real frontend opens with OAuth cookie only, no fixture token prompt or client bearer, no internal key exposure");
  const access=await page.evaluate(async token=>{
    const r=await fetch("/api/v1/access/context",{method:"POST",headers:{"Content-Type":"application/json",Authorization:"Bearer "+token},body:"{}"});
    return {status:r.status,body:await r.json()};
  },poison);
  assert.equal(access.status,200);
  assert.equal(access.body.code,0,JSON.stringify(access.body));
  assert.match(access.body.data.activeWorkspaceId,/^[0-9a-f-]{36}$/);
  assert.equal(access.body.data.isAdmin,false);
  console.log("PASS OAuth2 Proxy injects genuine ID token; API validates JWT and maps non-admin team");
  await page.goto(origin+"/generate/image?lang=zh-TW",{waitUntil:"domcontentloaded"});
  const segmented=await page.evaluate(async()=>{
    const c=document.createElement("canvas"); c.width=64;c.height=64;
    const g=c.getContext("2d");g.fillStyle="#abc";g.fillRect(0,0,64,64);g.fillStyle="#456";g.fillRect(10,10,40,40);
    const bytes=await new Promise(resolve=>c.toBlob(resolve,"image/png"));
    async function image(key){
      const form=new FormData(); form.append("requestId",crypto.randomUUID());
      form.append("points",JSON.stringify([{x:.5,y:.5,positive:true}]));
      form.append("file",bytes,"synthetic.png");
      const r=await fetch("/api/v1/image/segment",{method:"POST",headers:{"X-API-Key":key},body:form});
      const type=r.headers.get("content-type")||"";
      return {status:r.status,body:type.includes("json")?await r.json():await r.text()};
    }
    return {ok:await image("test-browser"),wrong:await image("test-internal")};
  });
  assert.equal(segmented.ok.status,200);assert.equal(segmented.ok.body.code,0,JSON.stringify(segmented.ok));
  assert(segmented.wrong.status>=400||segmented.wrong.body.code!==0,"internal key must not authorize A");
  console.log("PASS authenticated A route directly accepts only browser key and returns mask");
  for(const route of ["job/callback","generation/execute","render/frame","system/ready","unapproved"]){
    const r=await context.request.post(origin+"/api/v1/"+route,{data:{},headers:{"X-API-Key":"test-browser"},maxRedirects:0});
    assert([403,404,405].includes(r.status()),route+" must not reach private service ("+r.status()+")");
  }
  console.log("PASS signed browser session cannot reach private callback, execute or Render routes");
  await context.clearCookies();
  const logout=await context.request.post(origin+"/api/v1/access/context",{data:{},maxRedirects:0});
  assert.equal(logout.status(),401);
  console.log("PASS session removal revokes browser access");
} finally {
  await browser.close();
}

