import assert from "node:assert/strict";
import { appendFileSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import { spawn, spawnSync } from "node:child_process";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { setTimeout as delay } from "node:timers/promises";

const env = process.env;
const api = resolve(env.WORKSHOP_TEST_API);
const fe = resolve(env.WORKSHOP_TEST_FE);
const fixture = resolve(new URL("./stage_fixture.py", import.meta.url).pathname);
const { default: EmbeddedPostgres } = await import(pathToFileURL(env.WORKSHOP_EMBEDDED_PG));
const { chromium } = await import(pathToFileURL(fe + "/node_modules/playwright-core/index.mjs"));
const webPort = Number(env.WORKSHOP_TEST_WEB_PORT ?? 59535);
const apiPort = Number(env.WORKSHOP_TEST_API_PORT ?? 59536);
const dbPort = Number(env.WORKSHOP_TEST_DB_PORT ?? 59537);
const origin = "http://127.0.0.1:" + webPort;
const tmp = mkdtempSync("/tmp/workshop-browser-e2e-");
const dbPath = tmp + "/pg";
const pg = new EmbeddedPostgres({
  databaseDir: dbPath, user: "browsertest", password: "isolated",
  port: dbPort, persistent: false, onLog: () => {}, onError: console.error,
});
const children = [];
const dbName = "browser_test";
const dsn = "postgresql://browsertest:isolated@127.0.0.1:" + dbPort + "/" + dbName;
const procEnv = {
  ...env, PYTHONPATH: api + "/src",
  WORKSHOP_PHASE1_TEST_DSN: dsn,
  WORKSHOP_MIGRATION_DATABASE_URL: dsn.replace("postgresql:", "postgresql+asyncpg:"),
  WORKSHOP_MIGRATION_LOCAL_PLAINTEXT: "1",
  WORKSHOP_API_PORT: String(apiPort),
  WORKSHOP_TEST_ORIGIN: origin,
  WORKSHOP_TEST_IDS: tmp + "/ids.json",
};
function run(cmd, args, cwd, { background = false } = {}) {
  const options = { cwd, stdio: "inherit", env: procEnv };
  if (background) { const child = spawn(cmd, args, options); children.push(child); return; }
  assert.equal(spawnSync(cmd, args, options).status, 0, cmd + " failed");
}
async function ready(url, options) {
  for (let i = 0; i < 100; i++) {
    const response = await fetch(url, options).catch(() => null);
    if (response?.ok) return;
    await delay(170);
  }
  throw new Error("Readiness timed out: " + url);
}
let browser, started = false;
try {
  await pg.initialise();
  appendFileSync(dbPath + "/postgresql.conf", "\nunix_socket_directories = ''\nlisten_addresses = '127.0.0.1'\n");
  await pg.start();
  started = true;
  await pg.createDatabase(dbName);
  run(env.WORKSHOP_TEST_PYTHON, ["-m", "alembic", "upgrade", "head"], api);
  run(env.WORKSHOP_TEST_PYTHON, [fixture], api, { background: true });
  await ready("http://127.0.0.1:" + apiPort + "/api/system/v1/ready", {
    method: "POST", headers: { "x-workshop": "1", "content-type": "application/json" }, body: "{}",
  });
  const ids = JSON.parse(readFileSync(procEnv.WORKSHOP_TEST_IDS));
  run(process.execPath, ["node_modules/vite/bin/vite.js", "--mode", "queue-stage",
    "--host", "127.0.0.1", "--port", String(webPort), "--strictPort"], fe, { background: true });
  await ready(origin + "/tasks");
  browser = await chromium.launch({ headless: true, executablePath: env.WORKSHOP_CHROMIUM });
  const page = await browser.newPage();
  page.setDefaultTimeout(15000);
  const calls = [];
  page.on("response", (response) => {
    const url = new URL(response.url());
    if (url.pathname.startsWith("/api/generation/v1/"))
      calls.push({ path: url.pathname.split("/").at(-1), status: response.status(),
        team: url.searchParams.get("teamId"), type: response.headers()["content-type"],
        method: response.request().method(), body: response.request().postDataJSON() });
  });
  await page.goto(origin + "/tasks");
  await page.getByText("待儲存 2", { exact: true }).waitFor();
  await page.getByRole("button", { name: "SINGLE-EFEM", exact: true }).waitFor();
  assert.equal(await page.getByText("SINGLE-Beta", { exact: true }).count(), 0);
  await page.getByLabel("搜尋").fill("EFEM");
  await page.getByRole("button", { name: "搜尋", exact: true }).click();
  await page.getByRole("button", { name: "SINGLE-Failed", exact: true }).waitFor({ state: "detached" });
  await page.getByRole("button", { name: "SINGLE-EFEM", exact: true }).click();
  await page.waitForFunction(() => [...document.images].filter(
    (img) => img.src.startsWith("blob:") && img.complete && img.naturalWidth > 0,
  ).length === 6);
  assert.equal(new Set(calls.filter((x) => x.path === "preview" && x.status === 200
      && x.type === "image/png").map((x) => x.body.view)).size, 6);
  await page.getByRole("button", { name: "儲存", exact: true }).click();
  await page.getByText("SINGLE-EFEM: 已儲存", { exact: true }).waitFor();
  await page.goto(origin + "/tasks");
  await page.getByText("待儲存 1", { exact: true }).waitFor();
  await page.getByRole("button", { name: "SINGLE-Discard", exact: true }).click();
  await page.getByText("SINGLE-Discard: 待儲存", { exact: true }).waitFor();
  page.once("dialog", (dialog) => dialog.accept());
  await page.getByRole("button", { name: "廢棄結果", exact: true }).click();
  await page.getByText("SINGLE-Discard: 已廢棄", { exact: true }).waitFor();

  await page.goto(origin + "/tasks?teamId=beta");
  await page.getByRole("button", { name: "SINGLE-Beta", exact: true }).click();
  await page.getByText("SINGLE-Beta: 待儲存", { exact: true }).waitFor();
  assert.equal(await page.getByRole("button", { name: "儲存", exact: true }).count(), 0);
  assert.equal(await page.getByText("SINGLE-EFEM", { exact: true }).count(), 0);
  const deny = await page.request.post(origin + "/api/generation/v1/decision?teamId=beta", {
    data: { jobId: ids.beta[0], expectedAttempt: 1, action: "save" },
    headers: { "x-workshop": "1" },
  });
  assert.equal((await deny.json()).code, 403);
  await page.goto(origin + "/tasks?teamId=unentitled");
  await page.locator('[role="status"][data-severity="warning"]')
    .filter({ hasText: "Team access is not permitted." }).first().waitFor();

  await page.goto(origin + "/tasks");
  await page.getByText("待儲存 0", { exact: true }).waitFor();
  await page.getByLabel("模型名稱").fill("single-SINGLE-New Fixture");
  await page.getByLabel("描述").fill("A synthetic stand from the real browser test.");
  await page.getByRole("button", { name: "提交文字生成", exact: true }).click();
  await page.getByText("SINGLE-New Fixture: 排隊中", { exact: true }).waitFor();
  await page.goto(origin + "/tasks/" + ids.alphaFailed[0]);
  await page.getByRole("button", { name: "重新提交", exact: true }).click();
  await page.getByText("SINGLE-Failed: 排隊中", { exact: true }).waitFor();
  await page.goto(origin + "/models");
  await page.getByText("SINGLE-EFEM", { exact: true }).waitFor();
  assert.equal(await page.getByText("SINGLE-Beta-Saved", { exact: true }).count(), 0);
  await page.getByLabel("搜尋").fill("no matching model");
  await page.getByRole("button", { name: "搜尋", exact: true }).click();
  await page.getByText("暫無已儲存模型", { exact: true }).waitFor();
  await page.getByLabel("搜尋").fill("efem");
  await page.getByRole("button", { name: "搜尋", exact: true }).click();
  const remove = page.getByRole("button", { name: "刪除模型: SINGLE-EFEM", exact: true });
  page.once("dialog", (dialog) => dialog.dismiss());
  await remove.click();
  await remove.waitFor();
  page.once("dialog", (dialog) => dialog.accept());
  await remove.click();
  await page.getByText("暫無已儲存模型", { exact: true }).waitFor();
  await page.reload();
  await page.getByText("暫無已儲存模型", { exact: true }).waitFor();
  await page.goto(origin + "/models?teamId=beta");
  await page.getByText("SINGLE-Beta-Saved", { exact: true }).waitFor();
  assert.equal(await page.getByRole("button", { name: "刪除模型: SINGLE-Beta-Saved", exact: true }).count(), 0);
  const assetDeny = await page.request.post(origin + "/api/assets/v1/delete?teamId=beta", {
    data: { assetId: ids.betaSaved[1] }, headers: { "x-workshop": "1" },
  });
  assert.equal((await assetDeny.json()).code, 403);
  run(env.WORKSHOP_TEST_PYTHON, ["-c", `
import os
import psycopg
with psycopg.connect(os.environ["WORKSHOP_PHASE1_TEST_DSN"]) as conn:
    for asset, deleted in (("${ids.alphaSave[1]}", True), ("${ids.betaSaved[1]}", False)):
        assert conn.execute(
            "SELECT state, deleted_at IS NOT NULL FROM assets WHERE id=%s", (asset,)
        ).fetchone() == ("saved", deleted)
  `], api);
  const demo = await page.goto(origin + "/workshop-live-demo.html");
  assert.equal(demo.status(), 200);
  assert.equal(new URL(page.url()).pathname, "/workshop-live-demo.html");
  assert.match(await page.title(), /Robotic Workshop/);
  assert(calls.every((c) => c.method === "POST"));
  assert(calls.some((c) => c.path === "submit" && c.status === 200));
  assert(calls.some((c) => c.path === "retry" && c.status === 200));
  console.log("PASS: Chromium + real Vite proxy + stage API + migrated PostgreSQL; fixture private PNG reader");
  console.log(JSON.stringify({ requestCount: calls.length, paths: [...new Set(calls.map((c) => c.path))] }));
} finally {
  if (browser) await browser.close();
  for (const child of children.reverse()) {
    if (child.exitCode === null) {
      const stopped = new Promise((resolve) => child.once("exit", resolve));
      child.kill("SIGTERM");
      await Promise.race([stopped, delay(2000)]);
      if (child.exitCode === null && child.signalCode === null) child.kill("SIGKILL");
    }
  }
  if (started) await pg.stop();
  rmSync(tmp, { recursive: true, force: true });
}
