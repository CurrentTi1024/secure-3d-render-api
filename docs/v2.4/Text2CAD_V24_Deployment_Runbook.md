# Text2CAD V2.4 deployment (separate source; shared PG authority)

Current release requires Alembic head `0021_media_file_types` (10 Workbench tables / 125 columns), `TEXT_CAD_PROTOCOL=callback_v24`, and `TEXT_CAD_PROMPT_CHECK_URL` before admission. The historical 0006/0009 migrations are traversed by `upgrade head`; the current schema has no PromptCheck conversation table, provider_protocol column, or rolling rate ledger. Text2CAD needs no PG and the platform stores the final accepted generation prompt, not the dialogue. No extra scheduler or external queue.

## Upgrade and activation

- Before migration stop new submissions, drain existing accepted and queued work while the old compatible workers still run, then close admission and stop all old API/Worker writers. If admission is closed immediately, queued jobs remain queued; do not mistake that for a complete drain. Do not directly rewrite job states or release an unknown granted execution.
- Apply the pinned release `alembic upgrade head` with dedicated migration principal and verified backup; confirm `0021_media_file_types` in preflight. Roll matched API and both Worker binaries together. Only `callback_v24` is supported; do not start old receipt-mode binaries against the new schema. Historical six-view/GLB assets are retained.
- 配置 TEXT_CAD_URL、TEXT_CAD_PROMPT_CHECK_URL 為核准固定 HTTPS origins。WORKSHOP API 與 Text Worker 呼叫 execute / 多輪 PromptCheck 注入 X-API-Key: <WORKSHOP_INTERNAL_API_KEY>；Text 模型服務回呼使用共同私網密鑰及 X-Provider-Source: text。私網服務之間使用唯一 X-API-Key 頭；production（預設）須 32..512 ASCII URL-safe [A-Za-z0-9_-]，正式環境僅有兩個互不相同的值：WORKSHOP_INTERNAL_API_KEY（私網服務共用）與 IMAGE_CAD_BROWSER_API_KEY（公開 A-only）。明確 development 才可各自使用 test-internal、test-browser 或強密鑰，禁止互換。Vault 同步/注入的 Secret 僅在實際必要服務透過 secretKeyRef 使用，不提交正式密鑰、不送瀏覽器、不記錄 header 值。回呼另需 X-Provider-Source: image_video 或 text，共同密鑰核驗、來源列舉及 PG source fence（共用密鑰不識別個別服務）；無效/重複/不匹配回 HTTP403。固定私網 HTTPS、精確路由、NetworkPolicy、官網 Bearer/portal gate 仍必要。來源 IP 或 CIDR 不再作應用認證。 必須在同事的實際服務與安全邊界聯調後開啟。密鑰輪換先停止新 admission／排空既有計算與回呼，再切換兩端密鑰並恢復；不能混用舊/新密鑰。
- Keep `text.admission_open=false` during coordination. Read effective active PG policy rows and compare with Provider hard-stop configuration, then restore intended positive Text/global aggregate capacities and open admission via authorized `runtime/update` (scope, requestId, expectedUpdatedAt, changes). There is no providerProtocol runtime update field. Preserve other source settings; do not relax caps just because more Pods appeared.
- Callback Text worker admits only within shared global and Text source active quotas; there is no per-Text-worker quota or rolling-start ledger. The bounded short outbound HTTP dispatch does not hold a PG connection until job completion. API-key RPM/TPM and physical compute capacity remain Provider responsibilities; coordinate the shared key budgets.
- For rollback, stop new submissions, drain compatible work, stop writers and follow the verified backup/restore procedure in the [deployment guide](../../deploy/v2.4/README.md). 0021/0020 are forward-only; no receipt protocol switch on current schema.

## Verification and recovery

New Text jobs generate actual standard URDF ZIP (no format selector) and seven valid PNG previews; historical saved/retried GLB jobs retain their allocated format. The terminal receipt is stored separately in MinIO; Workbench accepts no raw XML advertised as ZIP and never rewrites verified bytes. Text source and Image source callbacks are distinct wire schemas: only Text supports application/zip, and even Text must match the PG allocated model type. A structurally invalid callback cannot release a permit; a confirmed terminal but semantic artifact mismatch releases the compute permit and becomes DELIVERY_INVALID. No output reaches review until the independent exact-key integrity/format/decode checks pass.

Persist every accepted prompt/options in PG and retain for authorized retry; no media expiry applies to Text. Source callback retries use exact event identity; unknown granted jobs retain quota only through the fixed final cutoff. On prolonged callback loss, the Text worker reads only the assigned receipt. Authorized operations recovery (verified stop of compute AND all writes, receipt first):
python -m workshop_api.v24_reconcile --source-scope text --request-id <attempt-uuid> --dispatch-id <dispatch-uuid> --execution-id <execution-uuid> --operator <verified-id> --evidence-id <incident-reference> --confirmed-compute-and-writes-stopped

Do not execute this CLI merely because a Pod restarted or HTTP timed out. Existing Image shutdown, monitoring, protected preview deployment order, and external production security gates remain applicable.

## Prompt Check（V2.4 新增）

新 Text 任務固定 URDF ZIP。平台設定 `TEXT_CAD_PROMPT_CHECK_URL` 對應可信私網 Text2CAD origin，且新任務必須使用 TEXT_CAD_PROTOCOL=callback_v24；未配置或不可用時新 Text 任務 fail closed（receipt_v23 已不支援），原已受理精確重放保留。開放前驗證真實上游 prompt-check 及 execute，設定整體期限 300s、Gateway text-create route ≥360s、前端390s；檢查持有獨立有界 HTTP pool，不持有 PG connection 或生成 permit。每輪由前端傳完整 messages，平台轉交無狀態私網服務；question/confirm 只回 stage/feedback，不建立 Job。前端確認 Y 且 passed 才提交獨立生成請求及最後完整 prompt；平台不存或重驗歷史對話，PromptCheck 不作安全授權。關閉新提交、排空舊在途品質檢查及佇列、套用現行 migration head，並同步發布前端、API、Text2CAD upstream 契約後才開放。舊 GLB 受理資料保留原格式，不重寫歷史收據；尚未完成的頁面內對話可重新開始。正式聯調未完成不宣稱上線。

### Prompt Check 超時與傳輸預算（V2.4 現行）

| 配置 | 預設 | 意義 |
|---|---:|---|
| `common_configs.job_policy.prompt_check_timeout_seconds` | 300 秒 | API 實際處理 deadline，修改 DB 即生效 |
| `access/context.runtimeLimits.promptCheckTimeoutMs` | 390000 ms | API 依 DB 數值加 90 秒傳輸裕量；前端直接使用，不另配置 |
| 外部 OAuth2 Gateway / Ingress | 預設至少 360 秒；全範圍建議至少 960 秒 | 以實際 PG 值及傳輸裕量設置，900 秒處理上限需逐段驗證；非業務限制 |
| 本機 OAuth2 Proxy fixture | 420 秒 | 實際 `--upstream-timeout`；CI 驗收預設 300 秒配置，不是完整 900 秒範圍的證據 |

無需因一般 DB 值變更重建或重啟 Web。公司外部 Gateway 仍須部署對應 route 期限；若現行公司 Gateway 較短，不能只改 PG 就期待更長請求成功。Base Compose 傳入 960 秒設定不會改寫 OAuth2 fixture 自身 420 秒 upstream 設定。等待中仍提示勿離開；超時 fail closed，不建立生成 job。

API 的 Docker `WORKSHOP_API_STOP_GRACE_PERIOD` 預設 `420s`；K8s 範例 `terminationGracePeriodSeconds: 420`。如調高預設 300s PromptCheck API deadline，請同步保留 API 關機緩衝，且先停止接新請求再 drain；意外斷線仍只能以同 requestId 重試或查既有 Job，不可繞過 Prompt Check。


### 生成派送上限與卡住任務的安全處理（2026-12-29）

正式生成派送（Image/Video 與 Text 分開配置）：`workbench.common_configs` 的 `job_policy` 下 Image/Video：`image_video_max_dispatch_retries=3`、`image_video_dispatch_retry_base_seconds=30`、`image_video_dispatch_retry_max_seconds=90`；Text：`text_max_dispatch_retries=1`、`text_dispatch_retry_base_seconds=60`、`text_dispatch_retry_max_seconds=60`。 僅未取得 PG claim 的 BUSY 或逾期未授權派送可重派；Image/Video 初次加三次最多四次 execute；Text 初次加一次最多兩次 execute，退避預設 Image/Video 30/60/90 秒、Text 60 秒（線性、無抖動，尊重較長的 retryAfterSeconds），Worker 空閒掃描每 60 秒。逾限以 DISPATCH_RETRY_EXHAUSTED 終止、原子釋放暫佔名額、失敗 staging 資產不發布；明確不可重試的 HTTP／業務 400/401/403/404/405/413/415/422 未授權時直接 DISPATCH_REJECTED。未授權舊 claim 拒絕；已授權的任何異常不得再次 execute 或盲目釋放，僅核對精確 receipt 或等待權威回呼。手動 retry 同 Job 新 attempt，自動計數歸零。正常排隊不增加次數；沒有新增表、欄位或外部 wire 變更。

查看真實 DB：

```sql
SELECT scope,max_active,worker_max_active,admission_open,cooldown_until FROM workbench.job_runtime_config;
SELECT config_key,config_value,is_active FROM workbench.common_configs WHERE config_group='job_policy';
SELECT j.source_type,e.id AS request_id,e.job_id,e.state,e.dispatch_retry_count,e.dispatch_id,e.execution_id,e.claimed_at,e.released_at,e.due_at FROM workbench.job_execute_log e JOIN workbench.generation_jobs j ON j.id=e.job_id WHERE e.state IN ('queued','dispatching','running','verifying') ORDER BY e.due_at;
```

緊急止血：授權運維透過現有 runtime/update 將受影響來源的 admissionOpen=false，停止新任務領取（既有已預佔的 dispatch 最遲依 45 秒窗口收斂；已 claim 任務不中斷）；檢查並修正上游後恢復。不可直接 UPDATE running=failed 或清除 execution_id；已授權者確認同一 execution 的推理與寫入都停止、檢查 receipt 後使用既有 v24_reconcile。配額下調只停止新 admission，不取消在途。


### 2026-12-30 平台逾時兜底

12/30 現行 Workbench 自身終止契約（Image/Video 與 Text 共用）：正式 claim 時以 PG 時鐘固定 generationDeadlineAt，Image/Video 預設 600 秒、Text 1800 秒（common_configs.job_policy.image_generation_timeout_seconds／text_generation_timeout_seconds）；排隊、BUSY、execute HTTP 不計。delivering 不延長期限，最多為 min(原期限, delivering 時間+delivery_timeout_seconds（預設120）)。首次到 deadline 查精確 receipt，缺失／不合法到固定 deadline+reconcile_grace_seconds（預設60） 再查一次（單次讀取整體10秒；Worker 掃描、PG/儲存中斷或重啟可能造成延後）。有效終態依原流程；最終仍無有效 receipt，PG 鎖下原子 failed、釋放 Workbench 邏輯名額、清 lease/due_at、discard staging 資產、記錄 callback_receipt.platformTimeout；GENERATION_TIMEOUT（未 release）或 DELIVERY_TIMEOUT（已 release）。成功回呼後交付驗證沿用 claim 快照中的 delivery_timeout_seconds（預設120秒）。禁止逾時終態後任何 stale callback/claim 更改結果；手動 retry 建立新 attempt 和獨立資產路徑。服務仍應在自己的硬截止停止推理及寫檔，Workbench 兜底僅撤銷平台授權，不能證明遠端物理 GPU/API call 已停止；Image 本地每 Pod 原子鎖，Text 實際 API key 容量節制依 provider。晚到匹配的終態 callback 對舊模型及七視角嘗試即時精確刪除（5 秒預算，失敗以原 file_ops 兜底），無 callback 則每日 GC 依 existing orphan grace 清理並於 receipt retention 窗口重新檢查同一組 keys；逾窗口若晚到 callback 仍可重登。receipt 依既有 retention 保存。無新增表欄位、無外部 wire 變更。


## Provider 實體容量驗收（12/30）
Provider 強制邊界（需雙方實機驗收）：取得 claim grant 前先原子預留真實容量，容量不足回明確未受理 BUSY；只有 grant ACK 才啟動一次。自 grant 後使用單調時鐘執行 Provider 本地配置期限（Workbench 預設 Image/Video 600s；Text 1800s）。claim ACK 不包含截止時間，開放 admission 前須與 DBA 實際有效 PG 值核對，兩端不會自動同步。到截止立即取消可取消的計算、禁止新的推理／LLM 呼叫及後續模型或預覽寫入；無法硬中止的 GPU kernel／外部 API 呼叫仍佔用實體容量直至實際停止，繼續拒絕超量請求，不冒發 delivering／權威 failed。確認計算與寫入不再進行後，依既有 callback/receipt 發 failed（GENERATION_TIMEOUT）；若平台已終止，此回呼只按遲到回呼規則處理，不得翻轉狀態。不得自行重跑已授權的 executionId。Workbench 的邏輯 permit 與 Provider 真實容量是不同層；60 秒後僅由平台有限對帳兜底，不保證遠端硬終止，不新增 wire 欄位。
