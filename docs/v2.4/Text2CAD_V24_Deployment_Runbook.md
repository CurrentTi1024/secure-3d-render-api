# Text2CAD V2.4 deployment (separate source; shared PG authority)

Use the same nine Workshop PG domain tables as Image2CAD V2.4. Migration 0006_text_callback_scope expands two existing source constraints; 0009_prompt_check_conversations adds the bounded, 24-hour auxiliary trusted-conversation receipt table. No extra scheduler or external generation queue. Fresh V2.4 deployment uses `TEXT_CAD_PROTOCOL=callback_v24`, matching PG source configuration, and `TEXT_CAD_PROMPT_CHECK_URL` configured before admission. The steps below apply when migrating existing receipt-mode installations.

## Upgrade and activation

- Deploy compatible binary and schema before source activation. Stop all old Stage1 Text API writers/worker admission before switching Text mode; old binaries cannot enforce the new Text gate. Shared PG rolling windows established by Stage1 stay intact, including Image and Text starts. No clearing global history to speed deployment.
- Roll out compatible API and Worker binary; keep TEXT_CAD_PROTOCOL=receipt_v23, the default. Existing WORKSHOP_TEXT_PROVIDER_FACTORY supplies the old adapter. Legacy Text behavior and six-view assets remain compatible.
- 配置 TEXT_CAD_URL、TEXT_CAD_PROMPT_CHECK_URL 為核准固定 HTTPS origins。WORKSHOP API 與 Text Worker 呼叫 execute / 多輪 PromptCheck 注入 X-API-Key: <WORKSHOP_INTERNAL_API_KEY>；Text 模型服務回呼使用共同私網密鑰及 X-Provider-Source: text。私網服務之間使用唯一 X-API-Key 頭；production（預設）須 32..512 ASCII URL-safe [A-Za-z0-9_-]，正式環境僅有兩個互不相同的值：WORKSHOP_INTERNAL_API_KEY（私網服務共用）與 IMAGE_CAD_BROWSER_API_KEY（公開 A-only）。明確 development 才可各自使用 test-internal、test-browser 或強密鑰，禁止互換。Vault 同步/注入的 Secret 僅在實際必要服務透過 secretKeyRef 使用，不提交正式密鑰、不送瀏覽器、不記錄 header 值。回呼另需 X-Provider-Source: image_video 或 text，共同密鑰核驗、來源列舉及 PG source fence（共用密鑰不識別個別服務）；無效/重複/不匹配回 HTTP403。固定私網 HTTPS、精確路由、NetworkPolicy、官網 Bearer/portal gate 仍必要。來源 IP 或 CIDR 不再作應用認證。 必須在同事的實際服務與安全邊界聯調後開啟。密鑰輪換先停止新 admission／排空既有計算與回呼，再切換兩端密鑰並恢復；不能混用舊/新密鑰。
- Close text admissionOpen=false via runtime/update, retain existing positive maxActive to drain queued/in-flight/verify under old protocol, then set maxActive=0 and stop old Text handlers. Same transaction guard checks no unfinished jobs and closed gate before providerProtocol switch. Deploy TEXT_CAD_PROTOCOL=callback_v24 with matching PG configuration, then restore positive aggregate Text/global capacity and admissionOpen=true. Full existing rolling history is preserved; pure protocol switch does not pause Image. If window history cannot be proven, keep source or global rate barrier as appropriate. Do not relax cap/delay because new pods appeared.
- Callback Text worker only admits under the shared global and Text source active quotas and rolling start windows; no business per-worker or per-Text-Pod count. The worker's short outbound HTTP dispatch remains bounded and does not hold a connection until task completion. API-key RPM/TPM and actual compute capacity are provider responsibilities; provider may have multiple simultaneous jobs per Pod but must coordinate shared key budgets.
- Protocol cutback uses the same drain/close/zero checks in the compatible binary. Never downgrade 0006 when Text callback evidence or nondefault gate/protocol exists. Existing Image callback continues unchanged.

## Verification and recovery

New Text jobs generate actual standard URDF ZIP (no format selector) and seven valid PNG previews; historical saved/retried GLB jobs retain their allocated format. The terminal receipt is stored separately in MinIO; Workbench accepts no raw XML advertised as ZIP and never rewrites verified bytes. Text source and Image source callbacks are distinct wire schemas: only Text supports application/zip, and even Text must match the PG allocated model type. A structurally invalid callback cannot release a permit; a confirmed terminal but semantic artifact mismatch releases the compute permit and becomes DELIVERY_INVALID. No output reaches review until the independent exact-key integrity/format/decode checks pass.

Persist every accepted prompt/options in PG and retain for authorized retry; no media expiry applies to Text. Source callback retries use exact event identity; unknown granted jobs retain quota only through the fixed final cutoff. On prolonged callback loss, the Text worker reads only the assigned receipt. Authorized operations recovery (verified stop of compute AND all writes, receipt first):
python -m workshop_api.v24_reconcile --source-scope text --request-id <attempt-uuid> --dispatch-id <dispatch-uuid> --execution-id <execution-uuid> --operator <verified-id> --evidence-id <incident-reference> --confirmed-compute-and-writes-stopped

Do not execute this CLI merely because a Pod restarted or HTTP timed out. Existing Image shutdown, monitoring, protected preview deployment order, and external production security gates remain applicable.

## Prompt Check（V2.4 新增）

新 Text 任務固定 URDF ZIP。平台設定 `TEXT_CAD_PROMPT_CHECK_URL` 對應可信私網 Text2CAD origin，且新任務必須使用 TEXT_CAD_PROTOCOL=callback_v24；未配置、不可用或仍 receipt_v23 時新 Text 任務 fail closed，原已受理精確重放保留。開放前驗證真實上游 prompt-check 及 execute，設定整體期限 300s、Gateway text-create route ≥360s、前端390s；檢查持有獨立有界 HTTP pool，不持有 PG connection 或生成 permit。每輪由前端送完整 messages，平台驗證短期對話與歷史摘要後才呼叫無狀態私網服務；question/confirm 只回 code0 stage/feedback，不建立 Job。僅可信 confirm+Y+passed 原子建立 Job。關閉 Text admission、排空在途舊品質檢查及舊 Text 佇列、執行 migration0009，並同步發布前端、API、Text2CAD upstream 新契約後再啟用，避免混用舊單次 PromptCheck 及 feedback 陣列。舊 GLB 受理資料保留原格式，不重寫歷史收據；逾期未完成對話需重新開始。正式聯調未完成不宣稱上線。

### Prompt Check 超時環境變數（V2.4 現行）

| 變數（秒） | 預設 | 可配置範圍 |
|---|---:|---|
| `common_configs.job_policy.prompt_check_timeout_seconds` | 300 | 1–900；API 單調邏輯期限，包含上游 connect/read；Gateway/Frontend ceiling 獨立 |
| `WORKSHOP_PROMPT_CHECK_GATEWAY_TIMEOUT_SECONDS` | API + 60 = 360 | 1–1200，至少 API + 30；僅 `POST /api/workbench/v1/job/text-create` |
| `WORKSHOP_PROMPT_CHECK_FRONTEND_TIMEOUT_SECONDS` | Gateway + 30 = 390 | 1–1500，至少 Gateway + 15；Nginx runtime-config，無需重新建置 |

在 Compose 的 `.env` 可只修改第一個值，另外兩個留空自動派生；`docker compose up -d --force-recreate api web` 讓更新值生效。公司 K8s 須同步變更 API/Web 環境變數及該路由外部 Ingress 等待設定，逐步排空現行請求再重啟。網站自行整合前端可使用 `VITE_WORKSHOP_PROMPT_CHECK_FRONTEND_TIMEOUT_SECONDS`（Vite build/dev fallback），正式 runtime config 優先。無全域放寬其他 route 的 HTTP deadline。等待中顯示不可重新整理或離開的提醒，並在瀏覽器 reload/close 前顯示原生離開確認，期間無 DB 連線或生成 permit 等待；超時仍 fail closed，不建立生成 job。

API 的 Docker `WORKSHOP_API_STOP_GRACE_PERIOD` 預設 `420s`；K8s 範例 `terminationGracePeriodSeconds: 420`。如調高 300s provider deadline，請同步保留 API 關機緩衝，且先停止接新請求再 drain；意外斷線仍只能以同 requestId 重試或查既有 Job，不可繞過 Prompt Check。


### 生成派送上限與卡住任務的安全處理（2026-12-29）

正式生成派送（Image/Video/Text 共用）：`workbench.common_configs` 的 `job_policy/max_dispatch_retries` 預設 3（0–10），僅未取得 PG claim 的 BUSY 或逾期未授權派送可重派；初次加三次最多四次 execute，退避預設 30/60/90 秒（線性、無抖動，尊重較長的 retryAfterSeconds），Worker 空閒掃描每 60 秒。逾限以 DISPATCH_RETRY_EXHAUSTED 終止、原子釋放暫佔名額、失敗 staging 資產不發布；明確不可重試的 HTTP／業務 400/401/403/404/405/413/415/422 未授權時直接 DISPATCH_REJECTED。未授權舊 claim 拒絕；已授權的任何異常不得再次 execute 或盲目釋放，僅核對精確 receipt 或等待權威回呼。手動 retry 同 Job 新 attempt，自動計數歸零。正常排隊不增加次數；沒有新增表、欄位或外部 wire 變更。

查看真實 DB：

```sql
SELECT scope,max_active,worker_max_active,admission_open,cooldown_until FROM workbench.job_runtime_config;
SELECT config_key,config_value,is_active FROM workbench.common_configs WHERE config_group='job_policy';
SELECT j.source_type,e.id AS request_id,e.job_id,e.state,e.dispatch_retry_count,e.dispatch_id,e.execution_id,e.claimed_at,e.released_at,e.due_at FROM workbench.job_execute_log e JOIN workbench.generation_jobs j ON j.id=e.job_id WHERE e.state IN ('queued','dispatching','running','verifying') ORDER BY e.due_at;
```

緊急止血：授權運維透過現有 runtime/update 將受影響來源的 admissionOpen=false，停止新任務領取（既有已預佔的 dispatch 最遲依 45 秒窗口收斂；已 claim 任務不中斷）；檢查並修正上游後恢復。不可直接 UPDATE running=failed 或清除 execution_id；已授權者確認同一 execution 的推理與寫入都停止、檢查 receipt 後使用既有 v24_reconcile。配額下調只停止新 admission，不取消在途。


### 2026-12-30 平台逾時兜底

12/30 現行 Workbench 自身終止契約（Image/Video 與 Text 共用）：正式 claim 時以 PG 時鐘固定 generationDeadlineAt，Image/Video 預設 600 秒、Text 900 秒（common_configs.job_policy.image_generation_timeout_seconds／text_generation_timeout_seconds）；排隊、BUSY、execute HTTP 不計。delivering 不延長期限，最多為 min(原期限, delivering 時間+delivery_timeout_seconds（預設120）)。首次到 deadline 查精確 receipt，缺失／不合法到固定 deadline+reconcile_grace_seconds（預設60） 再查一次（單次讀取整體10秒；Worker 掃描、PG/儲存中斷或重啟可能造成延後）。有效終態依原流程；最終仍無有效 receipt，PG 鎖下原子 failed、釋放 Workbench 邏輯名額、清 lease/due_at、discard staging 資產、記錄 callback_receipt.platformTimeout；GENERATION_TIMEOUT（未 release）或 DELIVERY_TIMEOUT（已 release）。成功回呼後交付驗證沿用 claim 快照中的 delivery_timeout_seconds（預設120秒）。禁止逾時終態後任何 stale callback/claim 更改結果；手動 retry 建立新 attempt 和獨立資產路徑。服務仍應在自己的硬截止停止推理及寫檔，Workbench 兜底僅撤銷平台授權，不能證明遠端物理 GPU/API call 已停止；Image 本地每 Pod 原子鎖，Text 實際 API key 容量節制依 provider。晚到匹配的終態 callback 對舊模型及七視角嘗試即時精確刪除（5 秒預算，失敗以原 file_ops 兜底），無 callback 則每日 GC 依 existing orphan grace 清理並於 receipt retention 窗口重新檢查同一組 keys；逾窗口若晚到 callback 仍可重登。receipt 依既有 retention 保存。無新增表欄位、無外部 wire 變更。


## Provider 實體容量驗收（12/30）
Provider 強制邊界（需雙方實機驗收）：取得 claim grant 前先原子預留真實容量，容量不足回明確未受理 BUSY；只有 grant ACK 才啟動一次。自 grant 後使用單調時鐘執行同一配置期限（Image/Video 600s；Text 900s）。到截止立即取消可取消的計算、禁止新的推理／LLM 呼叫及後續模型或預覽寫入；無法硬中止的 GPU kernel／外部 API 呼叫仍佔用實體容量直至實際停止，繼續拒絕超量請求，不冒發 delivering／權威 failed。確認計算與寫入不再進行後，依既有 callback/receipt 發 failed（GENERATION_TIMEOUT）；若平台已終止，此回呼只按遲到回呼規則處理，不得翻轉狀態。不得自行重跑已授權的 executionId。Workbench 的邏輯 permit 與 Provider 真實容量是不同層；60 秒後僅由平台有限對帳兜底，不保證遠端硬終止，不新增 wire 欄位。
