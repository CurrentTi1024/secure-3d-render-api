/** Genuine OAuth2 Robot Library administration/pinning regression, disposable synthetic stack only. */
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { createHash, randomUUID } from "node:crypto";
import { mkdirSync, readFileSync } from "node:fs";
import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

const origin=process.env.WORKSHOP_OAUTH2_ORIGIN||"http://127.0.0.1:52980";
const project=process.env.WORKSHOP_OAUTH2_PROJECT||"workshop-oauth2-fixture";
assert(/^workshop-[a-z0-9_-]+$/.test(project),"Explicit isolated Compose project required");
const apiContainer=project+"-api-1", dbContainer=project+"-postgres-1";
const here=path.dirname(fileURLToPath(import.meta.url));
const evidenceDir=path.resolve(here,"../../../.local/oauth2-evidence");
mkdirSync(evidenceDir,{recursive:true});
const feDir=process.env.WORKSHOP_E2E_FRONTEND;assert(feDir,"WORKSHOP_E2E_FRONTEND required");
const req=createRequire(path.resolve(feDir,"package.json"));const {chromium}=req("playwright-core");
const routes=readFileSync(path.join(feDir,"src/shared/public-api-routes.ts"),"utf8");
const proxy=readFileSync(path.join(here,"compose.oauth2.yaml"),"utf8");
for(const route of ["library/update","library/delete"]){assert(routes.includes('"'+route+'"'));assert(proxy.includes("http://api:8000/api/workbench/v1/library/"));}
const uuid=(id)=>{assert(/^[0-9a-f-]{36}$/i.test(id));return id};
function docker(args){return execFileSync("docker",args,{encoding:"utf8",stdio:["ignore","pipe","pipe"]}).trim()}
function sql(query){return docker(["exec",dbContainer,"psql","-U","workshop","-d","robotic-3d-workbench","-Atq","-v","ON_ERROR_STOP=1","-c",query])}
function flags(){return JSON.parse(sql(`SELECT json_build_object(
 'team',(SELECT read_only FROM workbench.team_workspaces WHERE official_team_id='local-fixture-team'),
 'global',(SELECT value_json->'readOnly' FROM workbench.common_configs WHERE config_group='workshop_policy' AND config_key='read_only')
)::text`))}
function setFlags(team,global){
  assert(typeof team==="boolean"&&typeof global==="boolean");
  sql(`BEGIN;
UPDATE workbench.team_workspaces SET read_only=${team} WHERE official_team_id='local-fixture-team';
UPDATE workbench.common_configs SET value_json='{"readOnly":${global}}'::jsonb WHERE config_group='workshop_policy' AND config_key='read_only';
COMMIT;`);
  assert.deepEqual(flags(),{team,global});
}
assert.equal(docker(["inspect",dbContainer,"--format",'{{index .Config.Labels "com.docker.compose.project"}}']),project);
assert.equal(docker(["exec",apiContainer,"python","-c","import os; print(os.getenv('WORKSHOP_OAUTH2_FIXTURE'),os.getenv('WORKSHOP_FIXTURE_MODE'),os.getenv('WORKSHOP_COMPOSE_LOCAL_STORAGE'),os.getenv('WORKSHOP_ENV'))"]),"1 1 1 development");
assert.equal(sql("SELECT current_database()"),"robotic-3d-workbench");
assert.equal(sql("SELECT count(*) FROM workbench.team_workspaces WHERE official_team_id='local-fixture-team' AND members @> jsonb_build_array(jsonb_build_object('nt','local-fixture-member'))"),"1");
assert.deepEqual(flags(),{team:false,global:false},"Requires writable synthetic baseline");
let changed=false;
function thaw(){if(changed){setFlags(false,false);changed=false;console.log("PASS disposable team/global flags restored")}}
for(const signal of ["SIGINT","SIGTERM"])process.once(signal,()=>{try{thaw()}finally{process.exit(signal==="SIGINT"?130:143)}});
function stockSnapshot(id){return JSON.parse(sql(`SELECT json_build_object('revision',revision,'visible',visible,'deleted',deleted_at IS NOT NULL,'manifest',file_manifest,'modelKey',model_key,'vendorId',vendor_id,'categoryId',category_id,'referenceUrl',reference_url)::text FROM workbench.robot_library_assets WHERE id='${uuid(id)}'`))}
function assemblyPins(id){return JSON.parse(sql(`SELECT assembly_dependencies::text FROM workbench.assets WHERE id='${uuid(id)}'`))}
const browser=await chromium.launch({channel:"chrome",headless:true,args:["--no-proxy-server"]});
async function login(email){
  const ctx=await browser.newContext({viewport:{width:1440,height:900}});
  const p=await ctx.newPage();
  await p.goto(origin+"/",{waitUntil:"domcontentloaded"});
  await p.locator('input[name="login"]').fill(email);
  await p.locator('input[name="password"]').fill("workshop-test-password");
  await p.locator('button[type="submit"]').click();
  await p.waitForURL(u=>u.pathname==="/dex/approval"||(u.origin===origin&&u.pathname==="/"),{timeout:30000});
  if(new URL(p.url()).pathname==="/dex/approval")await p.getByRole("button",{name:"Grant Access"}).click();
  await p.waitForURL(u=>u.origin===origin&&u.pathname==="/",{timeout:30000});
  assert((await ctx.cookies()).some(c=>c.name==="_oauth2_proxy"&&c.httpOnly));return {ctx,p};
}
async function response(ctx,route,data={},workspaceId){return ctx.request.post(origin+"/api/workbench/v1/"+route,{data,timeout:60000,headers:workspaceId?{"X-Workspace-Id":workspaceId}:undefined})}
async function call(ctx,route,data={},workspaceId){const r=await response(ctx,route,data,workspaceId);assert.equal(r.status(),200,route);const j=await r.json();assert.equal(j.code,0,route+" "+JSON.stringify(j).slice(0,450));return j.data}
async function deny(ctx,route,data,code,workspaceId){const r=await response(ctx,route,data,workspaceId);assert.equal(r.status(),200,route);assert.equal((await r.json()).code,code,route+" denied");}
async function list(ctx,keyword,categoryId,vendorIds=[],includeUnlisted=false){return call(ctx,"asset/list",{scope:"library",keyword,page:1,pageSize:9,...(categoryId?{categoryId}:{}),vendorIds,includeUnlisted});}
async function detail(ctx,id,includeUnlisted=false){return call(ctx,"asset/detail",{assetId:id,source:"library",includeUnlisted});}
async function taxonomy(ctx,group,title,key){return call(ctx,"config/upsert",{group,displayName:title,key,value:{},active:true,requestId:randomUUID()})}
const urdf=Buffer.from(`<robot name="oauth_fixture_arm">
<link name="base"><visual><geometry><box size="0.3 0.3 0.3"/></geometry><material name="blue"><color rgba="0.2 0.45 0.85 1"/></material></visual></link>
<link name="flange"><visual><origin xyz="0.28 0 0"/><geometry><box size="0.6 0.1 0.1"/></geometry><material name="orange"><color rgba="0.95 0.55 0.15 1"/></material></visual></link>
<joint name="axis" type="revolute"><parent link="base"/><child link="flange"/><origin xyz="0 0 0.20"/><axis xyz="0 0 1"/><limit lower="-1" upper="1" effort="1" velocity="1"/></joint></robot>`);
const sha=createHash("sha256").update(urdf).digest("hex");
const card=(p,name)=>p.locator(".library-result-list li").filter({has:p.getByText(name,{exact:true})});
async function searchCatalog(p,name,workspaceId){
  await p.bringToFront();
  await p.goto(origin+"/library?lang=zh-TW"+(workspaceId?"&teamId="+workspaceId:""),{waitUntil:"domcontentloaded"});
  const search=p.locator(".stage-catalog-search");
  await search.locator("input[type=search]").fill(name);
  const done=p.waitForResponse(r=>r.url().endsWith("/api/workbench/v1/asset/list")&&r.request().method()==="POST"&&r.request().postDataJSON()?.keyword===name,{timeout:30000});
  await search.locator("button[type=submit]").click();assert.equal((await done).status(),200);
}
const facetPattern=(label)=>new RegExp("^"+label.replace(/[.*+?^${}()|[\]\\]/g,"\\$&")+"(?:\\s|$)");
const categoryQuick=(p,c)=>p.locator(".library-category-filter").getByRole("radio",{name:facetPattern(c.displayName)});
const vendorOption=(p,v)=>p.locator(".library-facet-picker-vendor .vendor-filter-options").getByRole("button",{name:facetPattern(v.displayName)});
async function openVendor(p){
  const trigger=p.getByTestId("vendor-facet-trigger");
  await trigger.waitFor({timeout:30000});
  if((await trigger.getAttribute("aria-expanded"))!=="true")await trigger.click();
  const menu=p.locator(".library-facet-picker-vendor .vendor-filter-options");
  await menu.waitFor({timeout:30000});
  await p.waitForFunction(()=>document.querySelector(".library-facet-picker-vendor .vendor-filter-options")?.getAttribute("aria-busy")==="false",{},{timeout:30000});
  return menu;
}
async function closeVendor(p){
  const trigger=p.getByTestId("vendor-facet-trigger");
  if((await trigger.getAttribute("aria-expanded"))==="true"){
    await p.locator(".library-facet-picker-vendor input").press("Escape");
    await p.locator(".library-facet-picker-vendor .vendor-filter-options").waitFor({state:"hidden"});
  }
}
async function chooseCategory(p,c){
  await closeVendor(p);
  const quick=categoryQuick(p,c);
  if(await quick.count()){await quick.click();return;}
  const trigger=p.getByTestId("category-facet-trigger");
  await trigger.click();
  const menu=p.locator(".library-facet-picker-category .category-filter-options");
  await menu.waitFor({timeout:30000});
  await p.waitForFunction(()=>document.querySelector(".library-facet-picker-category .category-filter-options")?.getAttribute("aria-busy")==="false",{},{timeout:30000});
  await menu.getByRole("button",{name:facetPattern(c.displayName)}).click();
  await menu.waitFor({state:"hidden"});
}
async function waitImages(p,selector){await p.locator(selector).first().waitFor({timeout:30000});await p.waitForFunction(sel=>{const i=document.querySelector(sel);return i&&i.complete&&i.naturalWidth>0},selector,{timeout:30000})}
async function openGroup(locator){await locator.waitFor({timeout:30000});if(!await locator.evaluate(e=>e.open))await locator.locator(":scope > summary").click();}
async function editorItem(p,category,vendor,name){
  const group=p.locator(".stage-source-category").filter({has:p.getByText(category,{exact:true})});
  await openGroup(group);
  const sub=group.locator(".stage-source-vendor").filter({has:p.getByText(vendor,{exact:true})});
  await openGroup(sub);
  const item=sub.getByRole("button",{name,exact:true});await item.waitFor({timeout:30000});
  await item.scrollIntoViewIfNeeded();return item;
}
async function searchPick(p,picker,group,existing,query=existing.displayName){
  const box=picker.getByRole("combobox");
  const response=p.waitForResponse(r=>r.url().endsWith("/api/workbench/v1/config/query")&&r.request().postDataJSON()?.group===group&&r.request().postDataJSON()?.keyword===existing.displayName,{timeout:30000});
  await box.fill(query);assert.equal((await response).status(),200);
  await picker.getByRole("option",{name:existing.displayName,exact:true}).waitFor({timeout:30000});
  assert.equal(await picker.locator(".library-taxonomy-add").count(),0,"Do not offer duplicate creation");
  await picker.getByRole("option",{name:existing.displayName,exact:true}).click();assert.equal(await box.inputValue(),existing.displayName);
}
async function createPick(p,picker,group,name,query=name){
  const box=picker.getByRole("combobox");
  const search=p.waitForResponse(r=>r.url().endsWith("/api/workbench/v1/config/query")&&r.request().postDataJSON()?.group===group&&r.request().postDataJSON()?.keyword===name,{timeout:30000});
  await box.fill(query);assert.equal((await search).status(),200);
  const add=picker.locator(".library-taxonomy-add");await add.waitFor({timeout:30000});
  const creating=p.waitForResponse(r=>r.url().endsWith("/api/workbench/v1/config/upsert")&&r.request().postDataJSON()?.displayName===name,{timeout:30000});
  await add.click();const resp=await creating;assert.equal(resp.status(),200);const result=await resp.json();assert.equal(result.code,0,JSON.stringify(result));
  await add.waitFor({state:"hidden",timeout:30000});assert.equal(await box.inputValue(),name);
  assert.equal(await box.getAttribute("aria-expanded"),"false");return {id:result.data.id,displayName:name};
}
const cleanupSeeds=[];let cleanupAdmin;
const suffix=String(Date.now()), originalName="OAuthLibraryOriginal-"+suffix, newName="OAuthLibraryUpdated-"+suffix, assemblyName="OAuthLibraryPin-"+suffix;
try {
  const admin=await login("local-fixture-admin@example.test"), member=await login("local-fixture-member@example.test");cleanupAdmin=admin.ctx;
  const rawLeaks=[];member.p.on("response",r=>{const ct=(r.headers()["content-type"]||"").toLowerCase();if(r.url().includes("/api/")&&(ct.startsWith("model/")||ct.startsWith("application/octet-stream")||ct.startsWith("application/zip")))rawLeaks.push(r.url())});
  const adminContext=await call(admin.ctx,"access/context"), memberContext=await call(member.ctx,"access/context");
  assert(adminContext.isAdmin&&adminContext.libraryAdmin);assert(memberContext.permissions.canEdit&&!memberContext.isAdmin);
  const memberSpace=memberContext.activeWorkspaceId;assert(memberSpace);
  const existingVendor=await taxonomy(admin.ctx,"vendor","OAuth Search Vendor "+suffix,"oauth-vendor-existing-"+suffix);
  const existingCategory=await taxonomy(admin.ctx,"category","OAuth Search Category "+suffix,"oauth-category-existing-"+suffix);
  const referenceOld="https://example.test/robot/original-"+suffix, referenceNew="https://example.test/robot/updated-"+suffix;
  await admin.p.bringToFront();await admin.p.goto(origin+"/library/upload?lang=zh-TW",{waitUntil:"domcontentloaded"});
  const form=admin.p.locator("form.library-admin-form");await form.waitFor({timeout:30000});
  await form.locator('input[required]').fill(originalName);
  const uploadVendor=form.locator(".library-taxonomy-picker").nth(0),uploadCategory=form.locator(".library-taxonomy-picker").nth(1);
  await searchPick(admin.p,uploadVendor,"vendor",existingVendor,existingVendor.displayName.replace(/[!-~]/g,c=>String.fromCharCode(c.charCodeAt(0)+0xFEE0)));await searchPick(admin.p,uploadCategory,"category",existingCategory);
  const oldVendor=await createPick(admin.p,uploadVendor,"vendor","OAuth Vendor A "+suffix);
  const oldCategory=await createPick(admin.p,uploadCategory,"category","OAuth Category A "+suffix,"  OAuth   Category   A  "+suffix+"  ");
  assert.equal(new URL(admin.p.url()).pathname,"/library/upload");
  await form.locator('input[type=url]').fill(referenceOld);
  const fullWidth=await form.locator(".library-admin-attachment").boundingBox(),detailsWidth=await form.locator(".library-admin-details").boundingBox();assert(fullWidth&&detailsWidth&&fullWidth.width>=detailsWidth.width*0.95,"Upload attachment spans full content width");
  const dropZone=form.locator(".library-admin-file-zone"),dropBounds=await dropZone.boundingBox();
  assert(dropBounds&&dropBounds.height>=192,"Roomy model file drop target");assert.equal(await dropZone.evaluate(e=>e.tagName),"BUTTON");
  const transfer=async (multiple)=>admin.p.evaluateHandle(({base64,multiple})=>{
    const bytes=Uint8Array.from(atob(base64),c=>c.charCodeAt(0));const dt=new DataTransfer();
    for(const name of multiple?["invalid-first.urdf","invalid-second.urdf"]:["oauth-fixture-arm.urdf"]){dt.items.add(new File([bytes],name,{type:"application/xml"}));}
    return dt;
  },{base64:urdf.toString("base64"),multiple});
  const multi=await transfer(true);await dropZone.dispatchEvent("drop",{dataTransfer:multi});await multi.dispose();
  await form.locator(".model-import-error").waitFor({timeout:30000});assert(await form.locator('button[type=submit]').isDisabled());
  await dropZone.scrollIntoViewIfNeeded();const single=await transfer(false);await dropZone.dispatchEvent("dragover",{dataTransfer:single});
  await admin.p.waitForFunction(()=>document.querySelector(".library-admin-file-zone")?.hasAttribute("data-drag-over"),{},{timeout:30000});
  await admin.p.screenshot({path:path.join(evidenceDir,"21-library-drag-highlight.png")});
  await dropZone.dispatchEvent("drop",{dataTransfer:single});await single.dispose();
  await dropZone.getByText("oauth-fixture-arm.urdf",{exact:true}).waitFor({timeout:30000});
  await admin.p.waitForFunction(()=>document.querySelector(".library-admin-form button[type=submit]")?.disabled===false,{},{timeout:30000});
  assert.equal(await dropZone.getAttribute("data-drag-over"),null);assert.equal(await form.locator(".model-import-error").count(),0);
  await admin.p.screenshot({path:path.join(evidenceDir,"20-library-upload-taxonomy.png")});
  const uploading=admin.p.waitForResponse(r=>r.url().endsWith("/api/workbench/v1/library/upload")&&r.request().method()==="POST",{timeout:180000});
  await form.locator('button[type=submit]').click();const upload=await uploading;
  assert.equal(upload.status(),200);const up=await upload.json();assert.equal(up.code,0,JSON.stringify(up).slice(0,500));const id=up.data.id;
  console.log("PASS signed drag/drop accepts one file, rejects multiple, highlight clears; searches existing taxonomy and creates new vendor/category in place");
  let uploaded=await detail(admin.ctx,id,true);
  if(!uploaded.visible)await call(admin.ctx,"library/visibility",{assetId:id,expectedRevision:uploaded.revision,requestId:randomUUID(),visible:true});
  const published=await detail(member.ctx,id,false);assert.equal(published.name,originalName);
  assert.deepEqual([...published.availableViews].sort(),["front","back","left","right","top","bottom","iso"].sort());
  const before=stockSnapshot(id);assert.equal(before.manifest.model.sha256,sha);assert.equal(before.deleted,false);assert.equal(before.visible,true);
  console.log("PASS actual Render validates and publishes a synthetic articulated URDF with seven views");

  // Create a real assembly containing two instances of the published library model and pin native bytes.
  const scene={schemaVersion:1,instances:[
    {id:"robot-a",assetId:id,assetRevision:published.revision,name:originalName,positionMm:[0,0,0],rotationDeg:[0,0,0],joints:{axis:0}},
    {id:"robot-b",assetId:id,assetRevision:published.revision,name:originalName,positionMm:[800,0,0],rotationDeg:[0,0,0],joints:{axis:0.35}}
  ]};
  const assembled=await call(member.ctx,"editor/save",{kind:"assembly",requestId:randomUUID(),name:assemblyName,scene});
  const assemblyId=assembled.id;assert(assemblyId);
  const pins=assemblyPins(assemblyId);assert(pins.length>=1);
  const dependency=pins.find(x=>x.assetId===id);assert(dependency);assert.equal(dependency.sha256,sha);assert.notEqual(dependency.key,before.modelKey);assert.deepEqual([...dependency.instanceIds].sort(),["robot-a","robot-b"]);
  console.log("PASS actual assembly save pins both instances and immutable native URDF bytes");

  const editBody={assetId:id,expectedRevision:published.revision,requestId:randomUUID(),name:newName,vendorId:oldVendor.id,categoryId:oldCategory.id,referenceUrl:referenceNew};
  await deny(member.ctx,"library/update",editBody,403);
  await deny(member.ctx,"library/delete",{assetId:id,expectedRevision:published.revision,requestId:randomUUID()},403);
  // Team-only readonly: admin shared library actions remain available, even in the explicitly selected frozen team.
  changed=true;setFlags(true,false);
  const teamAdmin=await call(admin.ctx,"access/context",{},memberSpace);
  assert.equal(teamAdmin.readOnly,false);assert.equal(teamAdmin.permissions.canEdit,true);assert.equal(teamAdmin.libraryAdmin,true);
  await searchCatalog(admin.p,originalName,memberSpace);
  assert.equal(await admin.p.getByTestId("workspace-readonly-badge").count(),0);
  const original=card(admin.p,originalName);await original.waitFor({timeout:30000});
  await original.getByTestId("library-edit").click();
  const dialog=admin.p.getByTestId("library-edit-dialog");await dialog.waitFor({timeout:30000});assert.equal(await dialog.locator('input[type=file]').count(),0,"Metadata-only edit must not offer replacement");
  await dialog.getByTestId("library-edit-name").fill(newName);
  const vendorPicker=dialog.getByTestId("library-edit-vendor"),categoryPicker=dialog.getByTestId("library-edit-category");
  await searchPick(admin.p,vendorPicker,"vendor",existingVendor);await searchPick(admin.p,categoryPicker,"category",existingCategory);
  const newVendor=await createPick(admin.p,vendorPicker,"vendor","OAuth Vendor B "+suffix);
  const newCategory=await createPick(admin.p,categoryPicker,"category","OAuth Category B "+suffix);
  await deny(member.ctx,"config/upsert",{group:"vendor",key:"forged-"+suffix,displayName:"Forged "+suffix,value:{},requestId:randomUUID()},403);
  await dialog.waitFor({timeout:30000});
  console.log("PASS signed edit searches existing taxonomy then creates and auto-selects different vendor/category; member cannot create");
  await dialog.getByTestId("library-edit-reference").fill(referenceNew);
  await admin.p.screenshot({path:path.join(evidenceDir,"13-library-edit.png")});
  const editResult=admin.p.waitForResponse(r=>r.url().endsWith("/api/workbench/v1/library/update")&&r.request().method()==="POST",{timeout:30000});
  await dialog.getByTestId("library-edit-save").click();
  const editedResponse=await editResult;assert.equal(editedResponse.request().headers().authorization,undefined);
  const editedRequest=editedResponse.request().postDataJSON(),edited=await editedResponse.json();
  assert.equal(edited.code,0,JSON.stringify(edited));assert.equal(edited.data.revision,published.revision+1);
  assert.equal(editedRequest.expectedRevision,published.revision);assert.equal(editedRequest.vendorId,newVendor.id);assert.equal(editedRequest.categoryId,newCategory.id);assert.equal(editedRequest.referenceUrl,referenceNew);
  await dialog.waitFor({state:"hidden",timeout:30000});
  let revised=await detail(member.ctx,id);assert.equal(revised.name,newName);assert.equal(revised.vendorId,newVendor.id);assert.equal(revised.categoryId,newCategory.id);assert.equal(revised.referenceUrl,referenceNew);
  const changedStock=stockSnapshot(id);assert.deepEqual(changedStock.manifest,before.manifest);assert.equal(changedStock.modelKey,before.modelKey);assert.equal(changedStock.deleted,false);assert.equal(changedStock.visible,true);
  assert.deepEqual(assemblyPins(assemblyId),pins);assert.equal((await list(member.ctx,originalName)).items.length,0);
  await deny(admin.ctx,"library/update",{...editBody,requestId:randomUUID()},409,memberSpace);
  assert.deepEqual(await call(admin.ctx,"library/update",editedRequest,memberSpace),edited.data);
  console.log("PASS signed admin browser edits name/vendor/category/reference in team readonly; revision/replay preserved and immutable source/pins unchanged");

  // Thaw team to inspect normal member catalog, facets and editor tree.
  setFlags(false,false);
  const filtered=await list(member.ctx,newName,newCategory.id,[newVendor.id]);assert.equal(filtered.items.length,1);assert.equal(filtered.items[0].id,id);
  assert(filtered.vendorFacets.some(x=>x.id===newVendor.id));assert(!filtered.vendorFacets.some(x=>x.id===oldVendor.id));
  assert.equal((await list(member.ctx,newName,oldCategory.id,[oldVendor.id])).items.length,0);
  await searchCatalog(member.p,newName);
  let revisedCard=card(member.p,newName);await revisedCard.waitFor({timeout:30000});
  assert.match(await revisedCard.innerText(),new RegExp(newVendor.displayName));
  assert.match(await revisedCard.innerText(),new RegExp(newCategory.displayName));
  assert.equal(await revisedCard.locator('a[href="'+referenceNew+'"]').count(),1);
  assert.equal(await revisedCard.getByTestId("library-edit").count(),0);assert.equal(await revisedCard.getByTestId("library-delete").count(),0);
  const categoryDone=member.p.waitForResponse(r=>r.url().endsWith("/api/workbench/v1/asset/list")&&r.request().postDataJSON()?.categoryId===newCategory.id,{timeout:30000});
  await chooseCategory(member.p,newCategory);
  await categoryDone;
  await openVendor(member.p);
  const vendorDone=member.p.waitForResponse(r=>r.url().endsWith("/api/workbench/v1/asset/list")&&r.request().postDataJSON()?.vendorIds?.includes(newVendor.id),{timeout:30000});
  await vendorOption(member.p,newVendor).click();
  await vendorDone;
  await revisedCard.waitFor({timeout:30000});
  assert.equal(await vendorOption(member.p,newVendor).getAttribute("aria-pressed"),"true");
  await member.p.screenshot({path:path.join(evidenceDir,"14-library-edited-filters.png")});
  await closeVendor(member.p);
  await member.p.goto(origin+"/editor/new?lang=zh-TW",{waitUntil:"domcontentloaded"});
  await editorItem(member.p,newCategory.displayName,newVendor.displayName,newName);
  assert.equal(await member.p.locator(".stage-source-list").getByRole("button",{name:originalName,exact:true}).count(),0);
  await member.p.screenshot({path:path.join(evidenceDir,"15-library-editor-taxonomy.png")});
  console.log("PASS public catalog search, metadata/facets, browser category/vendor filters and editor tree use edited metadata");

  // Independently filtered facet counts are across the complete visible set, not a page.
  const prefix="OAuthFacet-"+suffix;
  const seeds=cleanupSeeds;
  async function seed(name,vendor,category,visible,deleted=false){
    const r=await admin.ctx.request.post(origin+"/api/workbench/v1/library/upload",{timeout:180000,multipart:{file:{name:"oauth-fixture-arm.urdf",mimeType:"application/xml",buffer:urdf},name,vendorId:vendor.id,categoryId:category.id,requestId:randomUUID(),mediaSha256:sha}});assert.equal(r.status(),200);const data=await r.json();assert.equal(data.code,0,JSON.stringify(data).slice(0,400));
    const item=await detail(admin.ctx,data.data.id,true);let rev=item.revision;
    if(item.visible!==visible){const result=await call(admin.ctx,"library/visibility",{assetId:item.id,expectedRevision:rev,requestId:randomUUID(),visible});rev=result.revision;}
    if(deleted){const res=await call(admin.ctx,"library/delete",{assetId:item.id,expectedRevision:rev,requestId:randomUUID()});rev=res.revision;}
    seeds.push({id:item.id,revision:rev,deleted});return item.id;
  }
  for(let i=0;i<10;i++)await seed(prefix+"-"+i,i<5||i>=8?oldVendor:newVendor,i<8?oldCategory:newCategory,true);
  await seed(prefix+"-hidden",newVendor,oldCategory,false);
  await seed(prefix+"-deleted",newVendor,newCategory,true,true);
  const filteredList=(ctx,extra={})=>call(ctx,"asset/list",{scope:"library",keyword:prefix,page:1,pageSize:9,vendorIds:[],...extra});
  const count=(result,key,option)=>result[key].find(x=>x.id===option.id)?.count;
  const first=await filteredList(member.ctx), second=await filteredList(member.ctx,{page:2});
  assert.equal(first.total,10);assert.equal(first.items.length,9);assert.equal(second.items.length,1);assert.deepEqual(second.vendors,first.vendors);assert.deepEqual(second.categories,first.categories);
  assert.equal(count(first,"categories",oldCategory),8);assert.equal(count(first,"categories",newCategory),2);assert.equal(count(first,"vendors",oldVendor),7);assert.equal(count(first,"vendors",newVendor),3);
  const byA=await filteredList(member.ctx,{categoryId:oldCategory.id,vendorIds:[oldVendor.id]});assert.equal(byA.total,5);assert.equal(count(byA,"categories",oldCategory),5);assert.equal(count(byA,"categories",newCategory),2);assert.equal(count(byA,"vendors",oldVendor),5);assert.equal(count(byA,"vendors",newVendor),3);
  const zero=await filteredList(member.ctx,{categoryId:newCategory.id});assert.equal(count(zero,"vendors",newVendor),0);assert.equal(count(zero,"vendorFacets",newVendor),undefined);
  const byKeyword=await filteredList(member.ctx,{keyword:prefix+"-0"});assert.equal(byKeyword.total,1);assert.equal(count(byKeyword,"categories",oldCategory),1);assert.equal(count(byKeyword,"vendors",oldVendor),1);
  const hidden=await filteredList(admin.ctx,{includeUnlisted:true});assert.equal(hidden.total,11);assert.equal(count(hidden,"categories",oldCategory),9);assert.equal(count(hidden,"vendors",newVendor),4);
  await deny(member.ctx,"asset/list",{scope:"library",keyword:prefix,page:1,pageSize:9,vendorIds:[],includeUnlisted:true},403);
  await searchCatalog(member.p,prefix);
  const categoryButton=(c)=>categoryQuick(member.p,c);
  const vendorButton=(v)=>vendorOption(member.p,v);
  await categoryButton(oldCategory).waitFor({timeout:30000});
  assert.equal((await categoryButton(oldCategory).locator(".segmented-count").innerText()).trim(),"8");
  assert.equal((await categoryButton(newCategory).locator(".segmented-count").innerText()).trim(),"2");
  await openVendor(member.p);
  assert.equal((await vendorButton(oldVendor).locator(".vendor-count").innerText()).trim(),"7");
  assert.equal((await vendorButton(newVendor).locator(".vendor-count").innerText()).trim(),"3");
  const tags=await member.p.locator(".stage-library-tags").evaluateAll(rows=>rows.map(row=>Array.from(row.querySelectorAll(".library-card-tag"),tag=>({label:tag.getAttribute("title"),kind:tag.dataset.kind,tone:tag.dataset.tone,svg:!!tag.querySelector("svg"),background:getComputedStyle(tag).backgroundColor}))));
  assert(tags.length>=2);const palette=new Map();
  for(const row of tags){assert.equal(row.length,2);assert.deepEqual(row.map(tag=>tag.kind).sort(),["category","vendor"]);for(const tag of row){assert(tag.label&&tag.svg);assert.match(tag.tone,/^[0-5]$/);assert.notEqual(tag.background,"rgba(0, 0, 0, 0)");const key=tag.kind+":"+tag.label;if(palette.has(key))assert.deepEqual(palette.get(key),[tag.tone,tag.background]);else palette.set(key,[tag.tone,tag.background]);}}
  // Many persisted taxonomy options remain from isolated prior runs; the page must not horizontally overflow.
  async function fitsViewport(){ return member.p.evaluate(()=>document.documentElement.scrollWidth<=document.documentElement.clientWidth+1); }
  assert(await fitsViewport(),"Desktop filter/card layout overflows viewport");
  await member.p.setViewportSize({width:390,height:844});
  assert(await fitsViewport(),"Mobile filter/card layout overflows viewport");
  await member.p.screenshot({path:path.join(evidenceDir,"25-library-filter-mobile.png")});
  await member.p.setViewportSize({width:1440,height:900});
  await member.p.screenshot({path:path.join(evidenceDir,"22-library-facet-counts.png")});
  const categoryA=member.p.waitForResponse(r=>r.url().endsWith("/api/workbench/v1/asset/list")&&r.request().postDataJSON()?.categoryId===oldCategory.id,{timeout:30000});await chooseCategory(member.p,oldCategory);await categoryA;
  await openVendor(member.p);
  const vendorA=member.p.waitForResponse(r=>r.url().endsWith("/api/workbench/v1/asset/list")&&r.request().postDataJSON()?.vendorIds?.includes(oldVendor.id),{timeout:30000});await vendorButton(oldVendor).click();await vendorA;
  await openVendor(member.p);
  const categoryB=member.p.waitForResponse(r=>r.url().endsWith("/api/workbench/v1/asset/list")&&r.request().postDataJSON()?.categoryId===newCategory.id&&!r.request().postDataJSON()?.vendorIds?.length,{timeout:30000});await chooseCategory(member.p,newCategory);await categoryB;
  await openVendor(member.p);
  assert.notEqual(await vendorButton(oldVendor).getAttribute("aria-pressed"),"true");assert.equal(await vendorButton(newVendor).count(),0);
  await member.p.screenshot({path:path.join(evidenceDir,"23-library-facet-reset.png")});
  await closeVendor(member.p);
  // Force vendor selector search/scroll with 13 positive choices using unique synthetic assets.
  const manyPrefix="OAuthMany-"+suffix;const manyVendors=[];
  for(let i=0;i<13;i++){
    const vendor=await taxonomy(admin.ctx,"vendor","OAuth Manufacturer Long Name "+suffix+" "+String(i).padStart(2,"0"),"oauth-many-"+suffix+"-"+i);manyVendors.push(vendor);await seed(manyPrefix+"-"+i,vendor,oldCategory,true);
  }
  await searchCatalog(member.p,manyPrefix);const vendorMenu=await openVendor(member.p);
  assert(await fitsViewport());const scroll=await vendorMenu.evaluate(e=>({height:e.clientHeight,scrollHeight:e.scrollHeight,overflow:getComputedStyle(e).overflowY}));
  assert(scroll.height<=310&&scroll.scrollHeight>scroll.height&&["auto","scroll"].includes(scroll.overflow),"Many vendor options constrained to a vertically scrollable menu");
  const vendorSearch=member.p.locator(".library-facet-picker-vendor input");
  await vendorSearch.fill(manyVendors[12].displayName);await vendorButton(manyVendors[12]).waitFor({timeout:30000});
  assert.equal((await vendorButton(manyVendors[12]).locator(".vendor-count").innerText()).trim(),"1");
  assert.equal(await vendorButton(manyVendors[0]).count(),0);await vendorSearch.fill("");
  await member.p.screenshot({path:path.join(evidenceDir,"26-library-many-filters.png")});
  await member.p.setViewportSize({width:390,height:844});assert(await fitsViewport());
  await member.p.screenshot({path:path.join(evidenceDir,"27-library-many-filters-mobile.png")});
  await closeVendor(member.p);await member.p.setViewportSize({width:1440,height:900});
  console.log("PASS 13 positive vendor choices searchable; icon/color taxonomy tags stable across cards, desktop/mobile no horizontal page overflow");
  // Remove the temporary matrix from normal public catalog; keep only immutable soft-delete records.
  for(const seedItem of seeds.filter(x=>!x.deleted)){await call(admin.ctx,"library/delete",{assetId:seedItem.id,expectedRevision:seedItem.revision,requestId:randomUUID()});seedItem.deleted=true;}
  assert.equal((await filteredList(member.ctx)).total,0);assert.equal((await filteredList(admin.ctx,{includeUnlisted:true})).total,0);
  console.log("PASS real 12-asset count matrix: full pagination, same-dimension independence, search/visibility/deletion, signed category switch resets vendor; temporary assets soft deleted");

  // Global freeze keeps signed Admin shared mutations and controls available.
  setFlags(false,true);
  const globalAdmin=await call(admin.ctx,"access/context",{},memberSpace);assert.equal(globalAdmin.readOnly,false);assert.equal(globalAdmin.libraryAdmin,true);assert.equal(globalAdmin.permissions.canEdit,true);
  const globalConfig=await call(admin.ctx,"config/upsert",{group:"category",key:"frozen-"+suffix,displayName:"Frozen "+suffix,value:{},requestId:randomUUID()},memberSpace);assert(globalConfig.id);
  const globalEdit={...editedRequest,expectedRevision:revised.revision,requestId:randomUUID(),referenceUrl:referenceNew};
  const globalUpdated=await call(admin.ctx,"library/update",globalEdit,memberSpace);
  assert.equal(globalUpdated.revision,revised.revision+1);
  revised=await detail(member.ctx,id);
  await searchCatalog(admin.p,newName,memberSpace);const frozen=card(admin.p,newName);await frozen.waitFor({timeout:30000});
  assert.equal(await frozen.getByTestId("library-edit").count(),1);assert.equal(await frozen.getByTestId("library-delete").count(),1);
  await admin.p.screenshot({path:path.join(evidenceDir,"16-library-global-frozen.png")});
  console.log("PASS global readonly allows signed administrator shared config/update and retains management controls");

  // Shared catalog deletion allowed under both team and site readonly, including real confirm dialog.
  setFlags(true,true);
  await searchCatalog(admin.p,newName,memberSpace);const target=card(admin.p,newName);await target.waitFor({timeout:30000});
  await target.getByTestId("library-delete").click();
  const deletion=admin.p.getByTestId("library-delete-dialog");await deletion.waitFor({timeout:30000});
  assert.match(await deletion.innerText(),new RegExp(newName));
  await admin.p.screenshot({path:path.join(evidenceDir,"17-library-delete-confirm.png")});
  const deleting=admin.p.waitForResponse(r=>r.url().endsWith("/api/workbench/v1/library/delete")&&r.request().method()==="POST",{timeout:30000});
  await deletion.getByTestId("library-delete-confirm").click();
  const deleteResponse=await deleting;assert.equal(deleteResponse.request().headers().authorization,undefined);
  const deleteRequest=deleteResponse.request().postDataJSON(), deleted=await deleteResponse.json();assert.equal(deleted.code,0,JSON.stringify(deleted));assert.equal(deleted.data.deleted,true);assert.equal(deleted.data.revision,revised.revision+1);
  await deletion.waitFor({state:"hidden",timeout:30000});
  await target.waitFor({state:"hidden",timeout:30000});
  const after=stockSnapshot(id);assert.equal(after.deleted,true);assert.deepEqual(after.manifest,before.manifest);assert.equal(after.modelKey,before.modelKey);
  assert.deepEqual(await call(admin.ctx,"library/delete",deleteRequest,memberSpace),deleted.data);
  assert.equal((await list(admin.ctx,newName,undefined,[],true)).items.length,0);
  assert.equal((await list(member.ctx,newName)).items.length,0);
  await deny(admin.ctx,"asset/detail",{assetId:id,source:"library",includeUnlisted:true},404,memberSpace);
  await deny(member.ctx,"asset/detail",{assetId:id,source:"library"},404);
  await deny(member.ctx,"asset/preview",{assetId:id,source:"library",expectedRevision:deleted.data.revision,view:"front"},404);
  assert.deepEqual(assemblyPins(assemblyId),pins);
  await admin.p.screenshot({path:path.join(evidenceDir,"18-library-deleted-catalog.png")});
  console.log("PASS shared delete in team and global readonly: exact replay succeeds, soft-deleted item absent even in unlisted admin view, direct preview/detail denied; original and pinned manifests retained");

  thaw();
  assert((await call(member.ctx,"access/context")).permissions.canEdit);
  assert((await call(admin.ctx,"access/context")).libraryAdmin);
  // New editor cannot choose a deleted library source, but saved assembly can still open and render its historical pins.
  await member.p.goto(origin+"/editor/new?lang=zh-TW",{waitUntil:"domcontentloaded"});
  // Source arrays are committed together after all three catalog requests; the pinned
  // assembly row proves that the editor catalog is loaded before absence is checked.
  await member.p.locator(".stage-source-list").getByRole("button",{name:"ASSEMBLY-"+assemblyName,exact:true}).waitFor({timeout:30000});
  assert.equal(await member.p.locator(".stage-source-list").getByRole("button",{name:newName,exact:true}).count(),0);
  const opened=await call(member.ctx,"editor/open",{assetId:assemblyId,source:"workspace"});
  assert(opened.scene.instances.every(x=>x.pin?.assemblyId===assemblyId&&x.assetId===id));
  await member.p.goto(origin+"/editor/assemblies/"+assemblyId+"?lang=zh-TW",{waitUntil:"domcontentloaded"});
  await waitImages(member.p,".stage-assembly-canvas img[data-frame-bitmap=composite]");
  await member.p.screenshot({path:path.join(evidenceDir,"19-library-pinned-assembly.png")});
  assert.deepEqual(assemblyPins(assemblyId),pins);
  assert.deepEqual(rawLeaks,[],"Browser must not receive raw protected model bytes");
  console.log("PASS deleted library removed from new assembly catalog; actual historical pinned assembly opens/renders after edit and delete with unchanged native dependency digest; no browser raw-model responses");
} finally {
  try{thaw();if(cleanupAdmin)for(const seedItem of cleanupSeeds.filter(x=>!x.deleted)){try{await call(cleanupAdmin,"library/delete",{assetId:seedItem.id,expectedRevision:seedItem.revision,requestId:randomUUID()});seedItem.deleted=true;}catch(error){console.error("Synthetic seed cleanup incomplete",seedItem.id,error.message);}}}finally{await browser.close()}
}

