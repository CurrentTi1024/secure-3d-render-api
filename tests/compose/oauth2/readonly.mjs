/** Official OAuth/PG fixture read-only policy integration; never target real data. */
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { mkdirSync } from "node:fs";
import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

const origin=process.env.WORKSHOP_OAUTH2_ORIGIN||"http://127.0.0.1:52980";
const project=process.env.WORKSHOP_OAUTH2_PROJECT||"workshop-oauth2-fixture";
assert(/^workshop-[a-z0-9_-]+$/.test(project),"Explicit isolated Compose project required");
const apiContainer=project+"-api-1", dbContainer=project+"-postgres-1";
const evidenceDir=path.resolve(path.dirname(fileURLToPath(import.meta.url)),"../../../.local/oauth2-evidence");
mkdirSync(evidenceDir,{recursive:true});
const feDir=process.env.WORKSHOP_E2E_FRONTEND;
assert(feDir,"WORKSHOP_E2E_FRONTEND required");
const req=createRequire(path.resolve(feDir,"package.json"));
const {chromium}=req("playwright-core");

function docker(args) {return execFileSync("docker",args,{encoding:"utf8",stdio:["ignore","pipe","pipe"]}).trim()}
function sql(query) {return docker(["exec",dbContainer,"psql","-U","workshop","-d","robotic-3d-workbench","-Atq","-v","ON_ERROR_STOP=1","-c",query])}
function flagSnapshot() {return JSON.parse(sql(`SELECT json_build_object(
 'team',(SELECT read_only FROM workbench.team_workspaces WHERE official_team_id='local-fixture-team'),
 'global',(SELECT value_json->'readOnly' FROM workbench.common_configs WHERE config_group='workshop_policy' AND config_key='read_only')
)::text`))}
function setFlags(team,global) {
  assert(typeof team==="boolean"&&typeof global==="boolean");
  sql(`BEGIN;
UPDATE workbench.team_workspaces SET read_only=${team} WHERE official_team_id='local-fixture-team';
UPDATE workbench.common_configs SET value_json='{"readOnly":${global}}'::jsonb WHERE config_group='workshop_policy' AND config_key='read_only';
COMMIT;`);
  assert.deepEqual(flagSnapshot(),{team,global},"Synthetic flags must exactly match expected state");
}
// Fail closed: both isolated API marker and exact disposable DB + synthetic roster must match.
assert.equal(docker(["inspect",dbContainer,"--format",'{{index .Config.Labels "com.docker.compose.project"}}']),project);
assert.equal(docker(["exec",apiContainer,"python","-c","import os; print(os.getenv('WORKSHOP_OAUTH2_FIXTURE'),os.getenv('WORKSHOP_FIXTURE_MODE'),os.getenv('WORKSHOP_COMPOSE_LOCAL_STORAGE'),os.getenv('WORKSHOP_ENV'))"]),"1 1 1 development");
assert.equal(sql("SELECT current_database()"),"robotic-3d-workbench");
assert.equal(sql("SELECT count(*) FROM workbench.team_workspaces WHERE official_team_id='local-fixture-team' AND members @> jsonb_build_array(jsonb_build_object('nt','local-fixture-member'))"),"1");
assert.deepEqual(flagSnapshot(),{team:false,global:false},"Start this test only on the writable synthetic baseline");
let changed=false;
function restore() {
  if(!changed)return;
  setFlags(false,false);
  changed=false;
  console.log("PASS synthetic team/global flags restored to writable");
}
for(const signal of ["SIGINT","SIGTERM"]){
  process.once(signal,()=>{try{restore()}finally{process.exit(signal==="SIGINT"?130:143)}});
}

const browser=await chromium.launch({channel:"chrome",headless:true,args:["--no-proxy-server"]});
async function loginAs(email){
  const ctx=await browser.newContext({viewport:{width:1440,height:900}});
  const p=await ctx.newPage();
  await p.goto(origin+"/",{waitUntil:"domcontentloaded"});
  await p.locator('input[name="login"]').fill(email);
  await p.locator('input[name="password"]').fill("workshop-test-password");
  await p.locator('button[type="submit"]').click();
  await p.waitForURL(u=>u.pathname==="/dex/approval"||(u.origin===origin&&u.pathname==="/"),{timeout:30000});
  if(new URL(p.url()).pathname==="/dex/approval")await p.getByRole("button",{name:"Grant Access"}).click();
  await p.waitForURL(u=>u.origin===origin&&u.pathname==="/",{timeout:30000});
  assert((await ctx.cookies()).some(c=>c.name==="_oauth2_proxy"&&c.httpOnly));
  return {ctx,p};
}
async function response(ctx,route,data={},workspaceId){
  const r=await ctx.request.post(origin+"/api/workbench/v1/"+route,{data,timeout:30000,headers:workspaceId?{"X-Workspace-Id":workspaceId}:undefined});
  return r;
}
async function call(ctx,route,data={},workspaceId){
  const r=await response(ctx,route,data,workspaceId);assert.equal(r.status(),200,route);
  const j=await r.json();assert.equal(j.code,0,route+" "+JSON.stringify(j).slice(0,350));return j.data;
}
async function deny(ctx,route,data={},workspaceId){
  const r=await response(ctx,route,data,workspaceId);assert.equal(r.status(),200,route+" business status");
  assert.equal((await r.json()).code,403,route+" must deny read-only mutation");
}
async function createText(ctx,name,description){
  const conversationId=randomUUID(), messages=[{role:"user",content:description}];
  const base={conversationId,requestId:randomUUID(),name,messages,locale:"zh-TW"};
  const checked=await call(ctx,"job/text-create",base);
  assert.equal(checked.stage,"confirm");assert.equal(checked.passed,false);
  const accepted=await call(ctx,"job/text-create",{...base,requestId:randomUUID(),messages:[...messages,{role:"assistant",content:checked.feedback},{role:"user",content:"y"}]});
  assert.equal(accepted.stage,"passed");return accepted.job.jobId;
}
async function waitJob(ctx,jobId,phase){
  const limit=Date.now()+180000;
  do {const j=await call(ctx,"job/detail",{jobId});if(j.phase===phase)return j;if(["failed","pending_review","saved","discarded"].includes(j.phase)&&j.phase!==phase)throw Error("Unexpected fixture job phase "+j.phase);await new Promise(r=>setTimeout(r,1500));} while(Date.now()<limit);
  throw Error("Timeout waiting for "+phase);
}
const viewNames=["front","back","left","right","top","bottom","iso"];
async function previews(ctx,route,payload){
  for(const view of viewNames){const r=await response(ctx,route,{...payload,view});assert.equal(r.status(),200,view);assert.equal(r.headers()["content-type"],"image/png");assert.equal((await r.body()).subarray(0,8).toString("hex"),"89504e470d0a1a0a");}
}
async function readonlyContext(ctx,expectedActor,workspaceId){
  const c=await call(ctx,"access/context",{},workspaceId);
  assert.equal(c.actorNt,expectedActor);assert(c.activeWorkspaceId);assert.equal(c.readOnly,true);
  assert.deepEqual(c.permissions,{canRead:true,canEdit:false,canSubmitRegistration:false});
  return c;
}
let normalTitle;
async function readonlyHome(p,file){
  await p.goto(origin+"/?lang=zh-TW",{waitUntil:"domcontentloaded"});
  await p.getByTestId("workspace-readonly-home").waitFor({timeout:30000});
  await p.getByTestId("workspace-readonly-badge").waitFor({timeout:30000});
  const home=p.getByTestId("workspace-readonly-home");
  assert.deepEqual(await home.locator(".workbench-step").evaluateAll(elements=>elements.map(e=>e.dataset.step)),["01","02","03","04"]);
  assert.equal(await home.locator(".readonly-recent,.workbench-status,.workbench-demo-link").count(),0,"No invented history or editable tutorial");
  assert(normalTitle);assert.equal(await home.locator(".workbench-title h1").innerText(),normalTitle,"Same normal workbench title/layout");
  assert.equal(await home.locator(".readonly-home-mode").count(),1);
  const disabled=home.locator('button[aria-disabled="true"]');assert.equal(await disabled.count(),6);
  for(const button of await disabled.all()){assert((await button.getAttribute("data-blocked-reason"))?.length);assert.equal(await button.getAttribute("aria-description"),await button.getAttribute("data-blocked-reason"));assert.equal(await button.getAttribute("title"),null);assert.equal(await button.getAttribute("disabled"),null);}
  assert.equal(await home.getByRole("button",{name:"Robot Library",exact:true}).count(),2);
  if(file)await p.screenshot({path:path.join(evidenceDir,file)});
}
const mutatingRoutes=["job/create","job/text-create","job/retry","job/decide","asset/import","asset/rename","asset/delete","editor/open","editor/frame","editor/save","editor/surface-cut-source","editor/surface-cut-preview","editor/surface-cut-apply","editor/surface-cut-cancel"];

try{
  const member=await loginAs("local-fixture-member@example.test");
  const admin=await loginAs("local-fixture-admin@example.test");
  const other=await loginAs("local-fixture-multiteam@example.test");
  const initialMember=await call(member.ctx,"access/context");
  const initialAdmin=await call(admin.ctx,"access/context");
  const initialOther=await call(other.ctx,"access/context");
  assert(initialMember.permissions.canEdit&&initialMember.permissions.canSubmitRegistration);
  await member.p.locator(".workbench-title h1").waitFor({timeout:30000}); normalTitle=await member.p.locator(".workbench-title h1").innerText();
  await member.p.screenshot({path:path.join(evidenceDir,"24-normal-workbench.png")});
  assert(initialAdmin.isAdmin&&initialAdmin.libraryAdmin);
  assert.equal(initialAdmin.readOnly,false);
  assert.equal(initialAdmin.permissions.canEdit,false,"Implicit foreign admin default is inspect-only, not a frozen team");
  assert.equal(initialAdmin.permissions.canSubmitRegistration,false);
  assert(initialOther.permissions.canEdit);
  const explicitAdmin=await call(admin.ctx,"access/context",{},initialOther.activeWorkspaceId);
  assert.equal(explicitAdmin.activeWorkspaceId,initialOther.activeWorkspaceId);
  assert.equal(explicitAdmin.permissions.canEdit,true,"Explicit foreign admin selection is writable before freeze");
  // The default foreign admin team is visible but not editable until explicitly selected.
  await admin.p.getByTestId("workspace-readonly-home").waitFor({timeout:30000});
  const adminDefault=initialAdmin.workspaces.find(w=>w.id===initialAdmin.activeWorkspaceId);
  assert(adminDefault);
  const adminTrigger=admin.p.getByTestId("workspace-team-trigger");
  await adminTrigger.click();
  const sameTeam=admin.p.getByRole("option",{name:adminDefault.teamName,exact:true});
  await sameTeam.waitFor({timeout:30000});
  await sameTeam.click();
  await admin.p.getByTestId("workspace-readonly-home").waitFor({state:"hidden",timeout:30000});
  console.log("PASS actual admin implicit foreign default inspect-only; explicitly selecting same team unlocks normal workbench");
  // Fresh synthetic asset, pending result and failed retryable job; no real files.
  const suffix=Date.now();
  const savedName="OAuthReadonlySaved-"+suffix, pendingName="OAuthReadonlyPending-"+suffix, failedName="OAuthReadonlyFailed-"+suffix;
  const prompt="Robot gripper with one actuated hinge, base dimension 100 mm";
  const savedJobId=await createText(member.ctx,savedName,prompt);
  const pendingJobId=await createText(member.ctx,pendingName,prompt);
  const failedJobId=await createText(member.ctx,failedName,"Synthetic fail once:"+suffix);
  const savedJob=await waitJob(member.ctx,savedJobId,"pending_review");
  const saved=await call(member.ctx,"job/decide",{jobId:savedJobId,attemptNo:savedJob.attemptNo,requestId:randomUUID(),action:"save"});
  assert.equal(saved.state,"saved");
  const pending=await waitJob(member.ctx,pendingJobId,"pending_review");
  const failed=await waitJob(member.ctx,failedJobId,"failed");assert(failed.canRetry);
  const assets=await call(member.ctx,"asset/list",{scope:"single",keyword:savedName,page:1,pageSize:9});
  assert.equal(assets.items.length,1);const asset=assets.items[0];assert.equal(asset.id,saved.assetId);
  console.log("PASS seeded own saved model, pending review and retryable failed task while writable");

  changed=true;setFlags(true,false);
  await readonlyContext(member.ctx,"local-fixture-member");
  assert((await call(other.ctx,"access/context")).permissions.canEdit,"Team-specific freeze must not affect another team");
  const teamFrozenAdmin=await call(admin.ctx,"access/context",{},initialMember.activeWorkspaceId);
  assert.equal(teamFrozenAdmin.readOnly,false);assert.equal(teamFrozenAdmin.permissions.canEdit,true);assert.equal(teamFrozenAdmin.permissions.canSubmitRegistration,false);
  assert.equal(teamFrozenAdmin.libraryAdmin,true,"Team-only freeze does not disable shared library administration");
  await readonlyHome(member.p,"08-readonly-home.png");
  // Disabled mutations remain focusable/clickable only to explain the restriction.
  const home=member.p.getByTestId("workspace-readonly-home");
  const disabled=home.locator('button[aria-disabled="true"]');
  await member.p.evaluate(()=>{window.__readonlyIssues=[];window.addEventListener("workshop-api-issue",event=>window.__readonlyIssues.push(event.detail?.message));});
  for(const b of await disabled.all()){
    await b.scrollIntoViewIfNeeded();await b.hover();const rect=await b.boundingBox();assert(rect);await member.p.mouse.click(rect.x+rect.width/2,rect.y+rect.height/2);
    assert.equal(new URL(member.p.url()).pathname,"/");
  }
  await disabled.first().focus();await disabled.first().press("Enter");assert.equal(new URL(member.p.url()).pathname,"/");
  const notices=await member.p.evaluate(()=>window.__readonlyIssues);assert.equal(notices.length,7);assert(notices.every(x=>x==="READ_ONLY_WORKSPACE"));
  await member.p.locator(".workshop-api-toast.warning").waitFor({timeout:30000});
  await member.p.screenshot({path:path.join(evidenceDir,"28-readonly-blocked-warning.png")});
  await home.getByRole("button",{name:"Robot Library",exact:true}).first().click();await member.p.waitForURL(u=>u.pathname==="/library",{timeout:30000});await readonlyHome(member.p);
  for(const [label,route] of [["\u6211\u7684\u6a21\u578b","/models"],["\u4efb\u52d9\u4e2d\u5fc3","/tasks"]]){
    await member.p.locator(".rail-nav").getByRole("button",{name:label,exact:true}).click();await member.p.waitForURL(u=>u.pathname===route,{timeout:30000});await member.p.getByTestId("workspace-readonly-badge").waitFor({timeout:30000});await readonlyHome(member.p);
  }
  for(const route of ["/generate/image","/generate/text","/editor/new","/editor/models/"+asset.id,"/registration","/models?import=1","/workshop-live-demo.html?demo=1"]){
    await member.p.goto(origin+route,{waitUntil:"domcontentloaded"});
    await member.p.getByTestId("workspace-readonly-badge").waitFor({timeout:30000});
    assert(!/^\/(generate|editor|registration)(?:\/|$)/.test(new URL(member.p.url()).pathname),route+" must resolve to a safe read-only route");
    assert.equal(await member.p.locator(".generation-submit,.model-import-modal,.stage-assembly-editor").count(),0,route+" editable controls visible");
  }
  for(const route of mutatingRoutes)await deny(member.ctx,route);
  // Actual valid mutation payloads are also denied, not merely malformed requests.
  await deny(member.ctx,"job/retry",{jobId:failedJobId,expectedAttemptNo:failed.attemptNo,requestId:randomUUID()});
  await deny(member.ctx,"job/decide",{jobId:pendingJobId,attemptNo:pending.attemptNo,requestId:randomUUID(),action:"save"});
  await deny(member.ctx,"asset/delete",{assetId:asset.id,expectedRevision:asset.revision,requestId:randomUUID()});
  await deny(member.ctx,"editor/open",{assetId:asset.id,source:"workspace",expectedRevision:asset.revision});
  await deny(member.ctx,"editor/frame",{frameSeq:1,scene:{instances:[]},view:"iso"});
  assert.equal((await call(member.ctx,"job/detail",{jobId:pendingJobId})).phase,"pending_review");
  await previews(member.ctx,"job/preview",{jobId:pendingJobId,attemptNo:pending.attemptNo});
  await previews(member.ctx,"asset/preview",{assetId:asset.id,expectedRevision:asset.revision});
  assert.equal((await call(member.ctx,"editor/surface-cut-capability",{assetId:asset.id,expectedRevision:asset.revision})).enabled,false);
  const listed=await call(member.ctx,"asset/list",{scope:"single",keyword:savedName,page:1,pageSize:9});assert.equal(listed.items[0].id,asset.id);
  assert(Array.isArray((await call(member.ctx,"asset/list",{scope:"library",page:1,pageSize:9})).items));

  await member.p.goto(origin+"/tasks?lang=zh-TW",{waitUntil:"domcontentloaded"});
  const failedRow=member.p.getByRole("row").filter({hasText:failedName});
  await failedRow.waitFor({timeout:30000});
  assert.equal(await failedRow.getByRole("button",{name:/重試|重新提交/}).count(),0);
  await member.p.goto(origin+"/tasks/"+pendingJobId+"?lang=zh-TW",{waitUntil:"domcontentloaded"});
  await member.p.locator(".asset-six-modal img").first().waitFor({timeout:30000});
  assert((await member.p.locator(".asset-six-modal img").count())>=7);
  assert.equal(await member.p.locator(".asset-six-modal").getByRole("button",{name:/儲存|廢棄|重試|重新提交/}).count(),0);
  await member.p.waitForFunction(()=>[...document.querySelectorAll(".asset-six-modal img")].every(i=>i.complete&&i.naturalWidth>0));
  await member.p.screenshot({path:path.join(evidenceDir,"09-readonly-task-preview.png")});
  await member.p.goto(origin+"/models?lang=zh-TW",{waitUntil:"domcontentloaded"});
  const card=member.p.locator(".library-result-list li").filter({hasText:"SINGLE-"+savedName});
  await card.waitFor({timeout:30000});
  assert.equal(await card.getByRole("button",{name:/編輯|刪除|挑選參賽|重新命名/}).count(),0);
  await card.getByRole("button",{name:"檢視",exact:true}).click();
  await member.p.locator(".asset-six-modal img").first().waitFor({timeout:30000});
  assert((await member.p.locator(".asset-six-modal img").count())>=7);
  await member.p.waitForFunction(()=>[...document.querySelectorAll(".asset-six-modal img")].every(i=>i.complete&&i.naturalWidth>0));
  await member.p.screenshot({path:path.join(evidenceDir,"10-readonly-model-preview.png")});
  console.log("PASS team readonly: safe UI, direct mutations denied and saved/pending seven-view PNG/UI previews still available");

  // Global freeze affects non-admins only; the verified admin retains explicit target editing.
  setFlags(false,true);
  await readonlyContext(member.ctx,"local-fixture-member");
  await readonlyContext(other.ctx,"local-fixture-multiteam");
  const frozenAdmin=await call(admin.ctx,"access/context",{},initialOther.activeWorkspaceId);
  assert.equal(frozenAdmin.isAdmin,true);assert.equal(frozenAdmin.libraryAdmin,true);
  assert.equal(frozenAdmin.readOnly,false);assert.equal(frozenAdmin.permissions.canEdit,true);
  assert.equal(frozenAdmin.permissions.canSubmitRegistration,false);
  const config=await call(admin.ctx,"config/upsert",{group:"vendor",key:"readonly-admin-"+suffix,displayName:"Readonly Admin "+suffix,value:{},requestId:randomUUID()},initialOther.activeWorkspaceId);
  assert(config.id);
  await deny(other.ctx,"job/text-create");
  await readonlyHome(other.p,"11-global-freeze-member.png");
  await admin.p.reload({waitUntil:"domcontentloaded"});
  await admin.p.getByTestId("workspace-team-trigger").waitFor({timeout:30000});
  assert.equal(await admin.p.getByTestId("workspace-readonly-badge").count(),0);
  await admin.p.screenshot({path:path.join(evidenceDir,"12-global-freeze-admin.png")});
  assert(Array.isArray((await call(admin.ctx,"asset/list",{scope:"library",page:1,pageSize:9})).items));
  console.log("PASS global freeze denies member writes, verified explicit Admin retains edit and shared config write without delegated registration");
  restore();
  assert((await call(member.ctx,"access/context")).permissions.canEdit);
  assert((await call(other.ctx,"access/context")).permissions.canEdit);
  assert((await call(admin.ctx,"access/context")).libraryAdmin);
}finally{
  try{restore()}finally{await browser.close()}
}

