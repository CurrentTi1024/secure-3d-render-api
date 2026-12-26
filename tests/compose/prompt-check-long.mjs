// Actual Chromium, proxy, API, and delayed fixture provider. No production origin or data.
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import path from "node:path";
const {WORKSHOP_E2E_ORIGIN: origin, WORKSHOP_E2E_FRONTEND: frontend, WORKSHOP_FIXTURE_TOKEN: token}=process.env;
assert(process.env.WORKSHOP_COMPOSE_FIXTURE === "1" && origin && frontend && token?.length>=32);
const base=new URL(origin);
assert(base.protocol==="http:" && /^192\.168\.|^10\.|^172\.(1[6-9]|2\d|3[01])\./u.test(base.hostname));
const {chromium}=createRequire(path.resolve(frontend,"package.json"))("playwright-core");
const browser=await chromium.launch({channel:"chrome",headless:true,args:["--no-proxy-server"]});
try {
  const run=async(seconds)=>{
    const p=await browser.newPage({viewport:{width:1440,height:900}});
    try {
      await p.addInitScript(t=>window.workshopIdentity={getToken:()=>t},token);
      await p.goto(new URL("/generate/text?lang=zh-TW",base).href,{waitUntil:"domcontentloaded"});
      const name=p.locator(".model-name-control input"), prompt=p.locator(".generation-panel textarea"), submit=p.locator(".generation-submit");
      const input=`Slow${seconds} synthetic missing dimensions`;
      await name.fill(`PromptContract-${seconds}`); await prompt.fill(input);
      let requests=0;
      p.on("request",r=>{ if(r.url().endsWith("/api/v1/job/text-create")) requests++; });
      const response=p.waitForResponse(r=>r.url().endsWith("/api/v1/job/text-create"),{timeout:390_000});
      const start=Date.now(); await submit.click();
      const checking=p.locator("[data-phase=checking]"); await checking.waitFor();
      assert(await p.locator("[data-testid=prompt-check-no-refresh]").isVisible());
      assert(!await submit.isVisible() || await submit.isDisabled());
      assert.notEqual(await p.locator(".prompt-check-bot").evaluate(e=>getComputedStyle(e).animationName),"none");
      await p.waitForTimeout(280_000); assert(await checking.isVisible()); assert(!await submit.isVisible() || await submit.isDisabled());
      const result=await response; assert.equal(result.status(),seconds===295?200:504);
      const elapsed=Date.now()-start, body=await result.json();
      assert.equal(requests,1); assert(!body.data?.job);

      if(seconds===295){
        assert(elapsed>=294_000 && elapsed<310_000); assert.equal(body.code,0); assert.equal(body.data.passed,false);
        assert.equal(body.data.stage,"question");
        await p.getByTestId("prompt-answer").waitFor();
        assert.equal(await p.getByTestId("prompt-send").isDisabled(),true);
        await p.getByTestId("prompt-answer").fill("100 mm hinge"); assert(await p.getByTestId("prompt-send").isEnabled());
      } else {
        assert(elapsed>=298_000 && elapsed<340_000); assert.equal(body.code,504);
        await p.getByTestId("prompt-retry").waitFor();
        assert(await p.getByTestId("prompt-retry").isEnabled()); assert(p.url().includes("/generate/text"));
      }
      console.log(JSON.stringify({seconds,elapsed,code:body.code,requests,jobCreated:false,passed:true}));
    } finally { await p.close(); }
  };
  await Promise.all([run(295),run(310)]);
} finally { await browser.close(); }
