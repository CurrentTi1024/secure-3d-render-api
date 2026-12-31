# V2.4 rollout configuration (external qualification required)

For the same five services on one Docker Compose host (local or existing external PG/MinIO), see [Compose deployment](compose.md).

- Use the pinned release image and run `alembic upgrade head` with the dedicated migration principal and verified backup, after stopping old API/Worker writers. The required revision is `0026_library_asset_type` (10 tables / 135 columns); verify the exact revision in `public.alembic_version` and preflight before opening traffic. 0021 is historical; startup/readiness reject older heads. 0022 combines vendor links; 0023 moves formal job policy into three scoped runtime rows; 0024 removes the DB and environment multi-image switches; 0025 adds the single job deletion marker. Historical 0001–0012 are immutable. 0012 changes schema workshop -> workbench and replaces old role observations with local user_roles. No automatic promotion, no data copy, no mixed-version rolling cutover. See cutover below.
- python -m workshop_api.preflight prints only counts, table presence and migration head. It detects both public.projects and historical phase-one domain rows; the exact untouched bootstrap runtime row alone is not business data. Nonempty source or modified phase-one seed requires a deployment-owned reviewed reconciliation report, not merely a hash. Configure WORKSHOP_LEGACY_CUTOVER_EVIDENCE with the approved report file's SHA256 and WORKSHOP_LEGACY_CUTOVER_REPORT with its read-only mounted file path (example /var/run/workshop-cutover/reconciliation.json). Both API and Workers must receive the same two values and report. Report is a bounded local JSON document created and reviewed by authorized deployment operators; decline approval unless the actual migration/identity/object and rollback checks have been completed. CLI strict preflight validates exact source and target inventory immediately before opening traffic. Runtime readiness checks the same frozen source counts and target at least the approved baseline, allowing legitimate post-cutover additions but not disappearance below baseline. Count-only inventory cannot prove unchanged content or equivalent mappings: stop/revoke all old writers and reconcile actual record-level mappings independently. No startup bypass is permitted solely by setting an arbitrary digest.

- Set API `DATABASE_URL`, `PG_CA_FILE`, `MINIO_ENDPOINT_URL` (TLS), `MINIO_BUCKET`, `MINIO_ACCESS_KEY`, `MINIO_SECRET_KEY`, `MINIO_CA_BUNDLE` if needed, `WORKSHOP_ORIGIN`, `WORKSHOP_IDENTITY_FACTORY=company_module:factory`, `RENDER_URL`, `IMAGE_CAD_URL`, `WORKSHOP_INTERNAL_API_KEY`. Factory returns an authoritative async token verifier; no fabricated website token endpoint or demo fallback is included.
- Internal credentials: 私網服務之間使用唯一 X-API-Key 頭；production（預設）須 32..512 ASCII URL-safe [A-Za-z0-9_-]，正式環境僅有兩個互不相同的值：WORKSHOP_INTERNAL_API_KEY（私網服務共用）與 IMAGE_CAD_BROWSER_API_KEY（公開 A-only）。明確 development 才可各自使用 test-internal、test-browser 或強密鑰，禁止互換。Vault 同步/注入的 Secret 僅在實際必要服務透過 secretKeyRef 使用，不提交正式密鑰、不送瀏覽器、不記錄 header 值。回呼另需 X-Provider-Source: image_video 或 text，共同密鑰核驗、來源列舉及 PG source fence（共用密鑰不識別個別服務）；無效/重複/不匹配回 HTTP403。固定私網 HTTPS、精確路由、NetworkPolicy、官網 Bearer/portal gate 仍必要。來源 IP 或 CIDR 不再作應用認證。 Coordinate rotation and break-before-make deployment; company OAuth2 Proxy routes the five exact A paths directly to Image2CAD after official login/ACL. Browser attaches separate public A-only IMAGE_CAD_BROWSER_API_KEY (production runtime window.workshopDeployment.imageCadBrowserApiKey; VITE_IMAGE_CAD_BROWSER_API_KEY is development fallback only); it is not confidential or an authentication substitute. A-only key must not authorize execute, receipt or callback, and must differ from the shared internal key. No Workshop Backend relay. Health-only probes remain private and exempt.
- Company browser authentication: same-origin Cookie only; existing OAuth2 Proxy authenticates the user and injects official Bearer server-side. Browser C requests omit Authorization, Workshop API verifies through the identity factory. No manual token input, bridge or alternate browser login. Local synthetic acceptance uses actual OAuth2 Proxy + Dex; company keeps its immutable proxy. Private paths and keys stay server-side.
- Optional current-user display response headers: configure WORKSHOP_USER_NT_HEADER / WORKSHOP_USER_NAME_HEADER / WORKSHOP_USER_ID_HEADER / WORKSHOP_USER_DEPARTMENT_HEADER to actual same-origin response header names (defaults X-User-NT / X-User-Name / X-User-ID / X-User-Department; company names not confirmed). These are display-only, memory-only; missing fields preserve current values, changed NT forces authoritative context revalidation and old scope cancellation. Never expose response Bearer or token to frontend; no company proxy modification required. See [Platform API](../../docs/v2.4/Workshop_Platform_API_v2.4.md).
- Official roster import: official Bearer verifies NT, user_id, optional name and department fields; local PG determines role; no token team claim authorizes a workspace. Import an approved authoritative offline roster JSON via `python -m workshop_api.roster_sync --file roster.json --expect-count 75` (dry-run), then add `--apply --operator-nt APPROVED_OPERATOR_NT` for atomic write. Use explicit teamId, teamName, members and optional expectedUpdateTime for a reviewed existing team update; absent teams remain unchanged. No public import endpoint. See [roster import](../../docs/v2.4/Official_Roster_Import.md).
- Image and Text workers share PG atomic admission locks but use separate source capacities. Current runtime supports only callback_v24; IMAGE_CAD_PROTOCOL and TEXT_CAD_PROTOCOL default to callback_v24 and reject other values. No PG provider_protocol column or rolling rate ledger in the current schema. New Text admission requires TEXT_CAD_PROMPT_CHECK_URL; missing configuration fails closed. See the [Image runbook](../../docs/v2.4/Image2CAD_V24_Deployment_Runbook.md) and [Text runbook](../../docs/v2.4/Text2CAD_V24_Deployment_Runbook.md) for the exact close/drain/switch procedure, shared private service key, private ingress, and Text PromptCheck default timeout budget (300s DB/API / >=360s gateway / 390s UI; at least 960s gateway headroom if allowing the entire 900s DB range). Provider generation hard stops must be coordinated with the effective DB generation policies before opening admission; the claim ACK does not carry the deadline. For Image segmentation and propagation, default 120s processing requires >=155s gateway and 165s browser. Verify both route budgets on the actual company gateway. Do not mix binary releases with incompatible dispatch/schema semantics.
- API and two Worker roles are three containers in each of four Pods, not three additional services. Initial pool budget: (API 6 + Image Worker 3 + Text Worker 3) × 4 = 48 peak connections; one surge Pod => 60; add migration/observability and reserve for other services before requesting PG capacity. No persisted Render queue. The separate Render service uses private synchronous HTTP.
- Public ingress via company OAuth2 Proxy directs only explicit Workbench feature prefixes access/job/asset/editor/library/config/runtime/role/team and exact Image2CAD paths `image/segment`, `video/upload`, `video/segment`, `video/propagate`, `video/preview` (all POST under `/api/image2cad/v1/`) to their respective upstream. No entire-AP wildcard. /api/workbench/v1/internal/job-callback is private (X-API-Key + X-Provider-Source); never route internal/reconstruction/Text2CAD/Render or health probes to browser. Frontend serves static assets and React deep links only; dedicated host defaults to /, API feature routes take priority, unknown /api/* returns 404 (never SPA). No mandatory Web path prefix. Local isolated fixture may use explicit local relay; production does not.
- Example resources are starting measurements, not production capacity claims. Two simultaneous uploads per API process may each spool 250MB; 2Gi /tmp with bounded limits, measure actual CPU/disk/memory under max clips and rolling update. PG and MinIO tests here are disposable local infrastructure, not company production. Do not apply manifest until image digest, official identity/AI integrations, CA/permissions, legacy data mapping, GC/recovery and target capacity tests are verified.
- Deployment image: `docker build -t workshop-api-v24:local .`. The Dockerfile includes ffprobe via supported OS package, no real account secrets or proprietary models. Use a pinned digest from corporate registry in real deployment.


Local acceptance launches dedicated test fixtures only: `python scripts/verify-v24-release.py` (requires ALL WORKSHOP_V23_TEST_* loopback envs). This rejects unexpected skipped tests. Real FFmpeg/FFprobe boundary script runs in a read-only local API image without network; see verification record.

- The official asynchronous token verifier has a 5-second request deadline, 1-second capacity wait, and 32 real in-flight verifications per API process. A timed-out coroutine keeps its slot until it actually exits; no stale role/token fallback. The deployment adapter must use non-blocking I/O, its own verified TLS and cooperative cancellation. HTTP connection failures are sanitized as 503. Do not log token/claim values.

## Least-privilege inventory role
The migration owner is a dedicated principal authorized to create the workshop schema and aggregate-read the complete historical tables (no RLS/partition/view substitutions permitted). Do not use this privileged migration connection in API/Workers. The new migration adds workbench.legacy_source_counts(), a no-argument STABLE SECURITY DEFINER with fixed pg_catalog search_path, fixed schema-qualified table statements and no user-controlled SQL. It exposes only counts/table-presence/bootstrap-state and revokes default PUBLIC execution. It is not a business table. After migration, an authorized DBA grants exactly:
~~~sql
-- Replace placeholders with the *actual* API/Worker database roles.
-- In addition to their ordinary workshop schema/object grants:
GRANT USAGE ON SCHEMA workbench TO api_role, image_worker_role, text_worker_role;
GRANT EXECUTE ON FUNCTION workbench.legacy_source_counts() TO api_role, image_worker_role, text_worker_role;
GRANT SELECT ON public.alembic_version TO api_role, image_worker_role, text_worker_role;
-- No SELECT, INSERT, UPDATE, DELETE on historical public.projects / phase-one tables.
~~~
Before cutover, verify PUBLIC cannot execute the counter, the runtime roles lack legacy table SELECT/DML, migration owner can count all legacy source rows, and all three runtime roles have the explicit function EXECUTE. In deployments where a legacy owner differs, grant its read-only aggregate table access to the **function-owning migration role** only. A missing guard, altered security-definer/search-path or missing EXECUTE grant fails schema readiness. No automatic grants to guessed roles. Source counts are read at startup/readiness, and a consistent snapshot of target counts supports drift checks; measure readiness query latency under actual historical volume before setting cadence. Do not relax legacy drift detection by silently ignoring permission or count failures.

## Legacy reconciliation report (only when real legacy business data exists)

1. Stop old API/Worker writers and revoke their public table mutation permissions; retain backup and restore capability.
2. Run the read-only inventory CLI using the current database principal with normal SELECT on active workshop tables and explicit EXECUTE on workbench.legacy_source_counts(), without SELECT on old public data. Inspect the printed counts and migration head; a blocked status is expected until report approval.
3. Perform the actual authorized migration with verified official team/actor identities, object SHA/ownership, task state, current and pinned assembly references, soft deletion and visibility, and rehearse rollback. No code here invents those facts or executes that migration.
4. After completing reconciliation, run the inventory again and save only the approved counts in a review report. Schema: schemaVersion=1; decision="approved"; reviewedBy nonempty authorized operator identity; reviewedAt UTC RFC3339 Z timestamp; inventory exactly the CLI JSON object; checks exactly these keys, all true **only if independently verified**:
   - officialTeamAndActorMapping
   - objectChecksumsAndOwnership
   - activeJobsAndReviewState
   - assemblyPinnedReferences
   - softDeletesAndVisibility
   - rollbackRehearsed
   - legacyWritersStopped

   Do not store private record contents, credentials, object URLs, or full migration reports in this bounded 64KiB gate file. Keep the detailed approved audit record separately in the deployment owner's protected system. Do not fabricate a successful example report.
5. Pin the SHA256 of these exact file bytes and mount read-only; configure both environment variables for API, Workers, and CLI. Use the corporate secret/config management authority (not a browser-supplied report). Rerun strict preflight before first traffic; drift or incomplete proof fails closed. Reconciliation approval is an operator attestation and count consistency check, not cryptographic proof of identity mapping or object integrity.
6. When target additions occur during normal operations, API/Worker readiness allows counts at or above approved target baseline. The old source counts must remain fixed; any count drift or target disappearance requires investigation and new explicit evidence. The pre-cutover CLI always checks exact counts.

Do not downgrade the current database or deploy pre-callback binaries against the current schema. Follow the migration downgrade guards and restore an approved verified backup and matched prior release when required. Earlier schema revisions remain immutable and support legacy reconciliation without automatically removing business data or public.projects.

## Deployment example and entry points

The example names are illustrative; reuse the existing Deployment/Service identity
and selectors when rolling an installed environment, rather than applying a
second independently scheduled workload. This cleanup renamed the Python modules
to the stable entry points `workshop_api.bootstrap:create_app`, `python -m
workshop_api.bootstrap --scope image_video|text`, `workshop_api.preflight` and
`workshop_api.roster_sync`. Change image and commands together in the same
controlled rollout. Historical Alembic revision IDs remain unchanged; 0012–0013 and current AP path changes require coordinated cutover.
Do not inject old environment or expose historical test/stage entry points.

See [Operations and Observability](../../docs/v2.4/Operations_and_Observability.md)
for the tested read-only SQL and alert guidance.

### Offline legacy project inventory (optional)

For approved isolated JSON fixtures, `PYTHONPATH=src python -m
workshop_api.legacy_inventory --fixture ./synthetic.json` performs a read-only
count of legacy project/assembly references, version inconsistencies, orphaned
objects, deleted models, undo/redo and pending operations without connecting to
PG/MinIO. The UTF-8 fixture is at most 32 MiB and must have a projects list with
each ID and parsed body (not SQL dumps). Use synthetic or approved isolated
inputs only. This CLI never authorizes cutover: independently validate actual
object digests, pinned history, official team/actor mapping and outstanding work.
Never silently replace a missing historical pin with the current model.

### PostgreSQL 連線池獨立設定（V2.4）

三個 AP 直接使用 SQLAlchemy AsyncEngine + asyncpg，沒有自製池、Pgpool 或額外服務。每個 process 啟動時讀取 `WORKSHOP_PG_POOL_SIZE`（1–100）與 `WORKSHOP_PG_MAX_OVERFLOW`（0–100），未設定採角色預設；空值、負數、非整數與超界值拒絕啟動。SQLAlchemy 自己處理 lazy checkout/回收、pre-ping、溢出連線歸還，設定不影響生成並發。

| AP | Compose `.env` | 預設 pool / overflow |
|---|---|---:|
| Backend API | `WORKSHOP_API_PG_POOL_SIZE` / `WORKSHOP_API_PG_MAX_OVERFLOW` | 4 / 2 |
| Image Worker | `WORKSHOP_IMAGE_WORKER_PG_POOL_SIZE` / `WORKSHOP_IMAGE_WORKER_PG_MAX_OVERFLOW` | 2 / 1 |
| Text Worker | `WORKSHOP_TEXT_WORKER_PG_POOL_SIZE` / `WORKSHOP_TEXT_WORKER_PG_MAX_OVERFLOW` | 2 / 1 |

K8s 每個 container 指定共同鍵名的獨立值，實例見 `deployment.example.yaml`。修改後重建對應 AP container/Pod，無需重建 image；不可在同一 process 建立第二個連線池。Render/Web 不連 PG，migration/read-only CLI 用各自短期設定。

估算：平均 active connection ≈ transaction/s × 平均 transaction wall time(s)。例如單 Pod 60 tx/s × 20ms = 1.2 條平均在用連線（僅示例，不是正式測速）；以實際峰值/等待 P95 加安全餘裕選 pool size，overflow 只應對短暫突發。不能以生成的數分鐘時長直接換算 DB 連線。最大 session 預算 = Σ(每 AP 副本 × 每副本 process × (pool_size+max_overflow))；再加入 rollout maxSurge、migration/監控及其他服務。4 組 API+Image+Text、各一 process 時常用池容量 32、最大 48，rollout maxSurge1 最大 60；若獨立 deployment 或多 Uvicorn worker 則重新計算。

驗收重點：應用端 pool checkout wait/timeout、PG `pg_stat_activity` active/idle/idle-in-transaction、鎖等待、SQL P95/P99、CPU 和 shared DB 連線剩餘；若等待主要來自長交易或鎖，增加 pool 反而可能放大競爭。以公司實測為準，初期 75 隊不需要 Pgpool。

## 受控參賽唯讀政策

現行 0021 schema 中，DBA／授權平台維運人員可更新兩個布林開關：team_workspaces.read_only 與 common_configs(workbench_policy, global_read_only) 的 config_value，皆預設 false；非 Admin 有效 OR，已驗證 Admin 不受唯讀限制。通用 Web 配置 API 不可修改保留政策組。隊伍表不再有 is_active 欄位；淘汰隊伍應設 read_only=true，保持其歷史與資料。不要用此設定模擬官網截止時間。

先在實際公司 DB 以核准操作角色執行**只讀查詢**並確認唯一目標及目前值，禁止把參賽名單或憑證寫入 Git。以下 SQL 為操作示例，不自動執行：

```sql
SELECT team_id, read_only, updated_at, updated_by
FROM workbench.team_workspaces
WHERE team_id = '<APPROVED_TEAM_ID>';
SELECT config_group, config_key, config_value, is_active, updated_at
FROM workbench.common_configs
WHERE config_group = 'workbench_policy' AND config_key = 'global_read_only'
  AND is_active = true;
```

先以 **ROLLBACK** 演練個別隊伍或全站開關（不修改資料）；核准後再於維護窗口將對應交易最後的 ROLLBACK 改為 COMMIT。確認每次僅更新一筆，若零筆／多筆或舊值不符，取消。範例由可寫轉唯讀，解除時互換 true/false；避免同交易任意修改其他資料或隊伍資格，記錄核准維護單與操作時間。全站、隊伍皆以 updated_at 及目前值為條件避免覆蓋並行修改；更新 updated_at、updated_by，不變更 members。

```sql
BEGIN;
UPDATE workbench.team_workspaces SET read_only = true,
    updated_at = GREATEST(clock_timestamp(),updated_at+interval '1 microsecond'),
    updated_by = '<APPROVED_OPERATOR_NT>'
WHERE team_id = '<APPROVED_TEAM_ID>' AND read_only = false
  AND updated_at = '<APPROVED_CURRENT_UPDATED_AT>'::timestamptz
RETURNING team_id, read_only, updated_at, updated_by;
ROLLBACK;
```

```sql
BEGIN;
UPDATE workbench.common_configs
SET config_value = 'true'::jsonb,
    updated_by = '<APPROVED_OPERATOR_NT>',
    updated_at = GREATEST(clock_timestamp(),updated_at+interval '1 microsecond')
WHERE config_group = 'workbench_policy' AND config_key = 'global_read_only'
  AND is_active = true AND config_value = 'false'::jsonb
  AND updated_at = '<APPROVED_CURRENT_UPDATED_AT>'::timestamptz
RETURNING config_group, config_key, config_value, updated_at;
ROLLBACK;
```

全站或隊伍凍結後確認新生成、儲存、匯入、刪除、提交等操作 HTTP200 code=403；已驗證 Admin 共享及明確選定隊伍寫入仍允許，禁止代隊報名；已有執行或核驗、回呼照常完成，未 admission 的非 Admin 或原本地角色已撤銷的排隊任務停留；同一有效本地 Admin 角色世代 的任務仍可派發，解除唯讀後恢復處理。已儲存的歷史預覽與七視角（asset/job preview）仍可用，live editor/open、frame、save 需要 canEdit；凍結後回 HTTP200 code=403，裁切 capability enabled:false。不變更模型、任務結果或配額設定。平台沒有參賽提交寫入端點；外部官網須獨立遵守 canSubmitRegistration。勿以降版解除凍結；依目前政策列與 audit 欄位修改。不需要取消任務或重啟 Pod。公司 OAuth2 Proxy 的 A 直連只查登入與專用公開 key；前端唯讀隱藏操作，C 寫入必經 PG 政策。

## 0012 local role and AP cutover

DB name robotic-3d-workbench is provisioned/renamed explicitly by DBA; Alembic renames the schema only. Back up and verify restoration, stop all old writers, drain delegated jobs, delegated surface-cut intents and active surface-cut writes. Nonempty legacy role observations or historical role references require WORKBENCH_ROLE_CUTOVER_BACKUP_CONFIRMED=1, WORKBENCH_ROLE_CUTOVER_DRAIN_CONFIRMED=1, WORKBENCH_ROLE_CUTOVER_BACKUP_REF=<approved backup reference>. Active delegation always blocks migration. No obsolete grant row is promoted. Downgrade refused: restore verified backup and prior coordinated release. After cutover grant API SELECT/INSERT/DELETE user_roles, workers SELECT only. After 0014 DBA explicitly inserts approved canonical NT, role='admin', priority=0, updated_by (audit timestamps default now()). No staging schema remains. Verify actual SSO claim field mapping separately.

All new AP paths require colleague cutover together; no old public aliases. Callback changes from /api/v1/job/callback to /api/workbench/v1/internal/job-callback. Fresh environment uses only Alembic.

## K8s 探針規範（僅 Pod/私網）

| AP | Startup | Liveness | Readiness |
|---|---|---|---|
| Workbench backend | GET /health/live，允許 180s 初始化 | GET /health/live 無任何外部依賴 | GET /health/ready：3s PG head + source protocol，HTTP503 if unavailable |
| Image Worker | exec worker_health --scope image_video --probe live | 5s 心跳 marker、30s stale/PID | exec --probe ready，最近 bounded PG/protocol 成功 |
| Text Worker | exec worker_health --scope text --probe live | 同左，不因 AI 正常長任務重啟 | exec --probe ready |
| Render | GET /health/live（實際 Render 部署例） | GET /health/live process only | GET /health/ready，startup/native stall/drain｜正常忙碌仍 ready |
| Image2CAD / Text2CAD（同事服務） | 要求 GET /health/live + /health/ready 雙探針 | process/event loop only | 模型或 API client 初始化且能接單，異常 503，BUSY 由業務配額處理，不能等任務完成才 ready |

Workbench API 深度 schema/legacy cutover 檢核保留於 lifespan startup 和 preflight CLI，不在頻繁 probe 中重算 legacy counts。依賴 PG 故障只影響 readiness，不造成 liveness 重啟風暴；Render/生成服務故障保持獨立。Worker 用既有 pool 每 5s 取輕量 bounded PG 樣本，不開 HTTP port、不寫 DB heartbeat；exec 只讀本容器 /tmp 原子 marker/PID、無網路。API/Render/生成 health 均不得放入 OAuth2 public upstream；專用 Web 根 fallback 對 /health 或 /health/* 404。正式 Web Nginx 只是靜態 SPA，不負責 API 路由。Docker Compose isolated fixtures 實作同名 probes；正式 colleague services 尚待實際契約確認。

## 0013 單表名單與 audit cutover

0013 移除 member_nt、is_active、roster_revision、roster_updated_at，改用 canonical members JSONB 與 create_time/update_time/update_nt；資料庫原本 inactive 且有名單或未完成工作時必須阻斷 migration，不能自動讓未授權歷史成員取得資格。部署者先備份、獨立核對並排空/修正真實資格後才重試；舊 inactive 空名單保留且 read_only=true。歷史未知 username/create_time/update_nt 不杜撰。0013 的歷史欄位 update_time 已於 0014 統一為 updated_at；現行官方匯入及 admin readonly 核對 updated_at，匯入須實際 operator NT。0013 不可逆，必要時還原已驗證備份。

- GLB surface clipping: deploy matched Workbench API/Render/Frontend releases. DB workbench_policy.surface_edit_enabled=true with Render GLB_SURFACE_EDIT=1 enables the feature, subject to signing/config and authorization; false pauses platform operation without redeploy. Render requires Linux bounded cgroup memory >=2GiB and WORKER_MAX_INFLIGHT=1 (K8s container memory limit at least 2Gi, CPU limit 1 based on existing verified profile). A flag alone cannot override the capacity gate. Production signs preview IDs with the existing Vault-backed strong internal key (no extra production key). Local development only accepts a dedicated signing key configured in the Compose example.

- Multi-image generation is a standard capability with no DB or deployment toggle. All Image2CAD replicas must support the existing ZIP input contract; if the entire provider is unavailable, close the existing source admission rather than introduce a second feature flag. API 2Gi /tmp budget covers bounded two simultaneous 100MiB source archives + generated ZIP staging and existing video path. Migration 0016 seeds four DBA-managed numeric common_configs.workbench_policy keys; no PG table/column changes. `image_max_mb=10` (1..20), `video_max_mb=200` (1..200), `video_max_seconds=180` (1..180), `multi_image_max_count=16` (2..16; 0018). MB decimal ×1,000,000; effective multi aggregate min(per-photo bytes×count,100MiB). Update DB directly, no restart, no duplicate size/count/pixel env settings. Pixel, mask and provider safety limits remain independent.

### 0021 動態營運策略與配置種子
- Workbench 正式 generation/delivery/reconcile、重派與冷卻由 job_runtime_config 管理，PromptCheck、editor timeout 和前台 BUSY 退避由 common_configs.workbench_policy 管理。詳細 keys／初始值／單位見 [配置單一來源與 seed](../../docs/v2.4/Workbench_Config_Authority_Audit_20261231.md) 與 [PG 字典](../../docs/v2.4/Workbench_PG_Schema.md)。舊 generation / delivery / reconcile / PromptCheck env 只供歷史 migration seed；正式 Workbench 讀 PG，不是運行期 override。Gateway／Provider 獨立 transport/hard timeout 仍須配合。
- DB 變更影響新操作，已授權執行快照不變。0021 只將 `migration:runtime_policies` 標記的舊 900 秒 Text 預設升為 1800 秒；保留既有 DBA 值與既有 scoped retry 設定。Image/Video 預設 600 秒、重派三次（30/60/90 秒）；Text 預設 1800 秒、重派一次（60 秒）。在開放 admission 前讀回實際 active DB rows，對比正式 Gateway、Browser transport 預算與 Provider 本地硬截止，claim ACK 不攜帶截止時間，不能假設同步。
- 裁切營運功能可從 workbench_policy 調整；多圖無開關，Render 真實物理安全 gate、Provider ZIP 能力仍須驗收。0021 不新增表，只增 `common_configs.remark`，seed 既有配置表；詳細歷史見 PG 字典。

#### 開放生成前：只讀核對 PG 與 Model Provider

```sql
SELECT version_num FROM public.alembic_version;
SELECT config_key, config_value, remark, updated_at, updated_by
FROM workbench.common_configs
WHERE config_group = 'workbench_policy' AND config_key IN ('prompt_check_timeout_seconds','interactive_retry_base_seconds') AND is_active
ORDER BY config_key;
SELECT * FROM workbench.job_runtime_config ORDER BY scope;
```

第一個查詢必須為 `0026_library_asset_type`；後兩個查詢以公司 DB 實際值為準。DBA 調整後，由生成服務同事核對獨立硬截止；由 Gateway 維運核對互動路由的實際 transport 預算，避免平台允許的處理時間大於實際路徑。這些 SQL 不修改資料，也不代表已完成公司實機驗收。

### Fab LOD / 48-instance coordinated rollout

Deploy the matched Render version to **every Render replica first**, with all pods ready and private contract/48-instance gates verified. Then roll matching API and workers, and frontend last; browser uses the server-reported editorLimits. Do not mix old Render pods with new API's 48-instance or displayLods request shape. Keep existing original model safety limits. Before rolling back, consider persisted display_glb attachments and 48-instance assemblies: old API schemas/manifest allowlists cannot be assumed to accept these artifacts; use a reviewed compatible recovery release or verified backup, never silently discard original geometry or user assemblies. Do not downgrade the database.
