# Workshop V2.4 production operations and observability

This is a deployment runbook, not proof of a corporate monitoring integration. No public metrics or workflow endpoint is required. Use the existing central log collector and restricted DB/cluster monitoring role. Do not expose query strings, Authorization, X-API-Key, team names, source filenames, geometry, prompts or model storage keys in telemetry. Log only low-cardinality auth outcome/source; never raw secret values.

## API / Render

- API Docker disables standard access logs and emits sanitized `workshop_api request_id=... route=... http_status=... business_code=... duration_ms=...`. Request ID is server-generated and returned in X-Request-Id; route is fixed registered path or `unmatched`, no user path values. Unknown exceptions return HTTP500 code/message/data without internal diagnostics. Log type + request ID only, not exception messages.
- Ingress must similarly suppress/redact query strings and Authorization. Maintain distinct transport status and business code dashboards; HTTP200/code!=0 is not a transport failure.
- Render already logs fixed action, HTTP status, duration. Observe container CPU throttling, cgroup memory peak, OOM, restarts and 503 rejected frames separately from successful frame latency. Track cold/warm and approximate/exact workload in synthetic performance dashboards, not by logging raw assets.
- Suggested initial alarm: any OOM/restart or geometry confidentiality incident; rising 503 at observed 1 RPS sustained dense baseline; P95 > validated baseline for 5-minute sustained window. These are engineering thresholds, not a production SLA. Recalibrate after corporate load test.
- API identity verification is fail-closed, bounded at 32 active tasks per pod and 5s wait. Repeated 503 from token verifier after recovery (e.g. misbehaving SDK that ignores cancellation) requires operator investigation, not permissive auth fallback.

## Generation queue (restricted read-only monitoring queries)

The job table is user lifecycle and the execution log is the worker lifecycle. A successful AI receipt that releases its permit does not imply its files have been validated/published. Never automatically clear an unknown submission or stale permit simply from a dashboard threshold.

```sql
SELECT j.source_type, j.input_state, latest.state AS latest_attempt_state,
       a.state AS asset_state, count(*) AS jobs,
       EXTRACT(epoch FROM clock_timestamp()-min(j.created_at)) AS oldest_age_s
FROM workbench.generation_jobs j
LEFT JOIN LATERAL (
  SELECT id, state FROM workbench.job_execute_log e
  WHERE e.job_id=j.id
  ORDER BY e.attempt_no DESC LIMIT 1
) latest ON true
LEFT JOIN workbench.assets a ON a.attempt_id=latest.id
GROUP BY j.source_type,j.input_state,latest.state,a.state;

SELECT j.source_type, e.state, count(*) AS attempts,
       count(*) FILTER (WHERE e.admitted_at IS NOT NULL AND e.released_at IS NULL) AS active_ai_permits,
       count(*) FILTER (WHERE e.lease_until < clock_timestamp() AND e.state NOT IN ('succeeded','failed')) AS expired_leases,
       count(*) FILTER (WHERE e.execution_id IS NOT NULL AND e.due_at<=clock_timestamp() AND e.state='running') AS unreconciled
FROM workbench.job_execute_log e
JOIN workbench.generation_jobs j ON j.id=e.job_id
WHERE e.state NOT IN ('succeeded','failed')
GROUP BY j.source_type,e.state;

SELECT j.source_type, count(*) AS finished_attempts,
       count(*) FILTER (WHERE e.state='failed') AS failed_attempts,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY EXTRACT(epoch FROM e.released_at-e.claimed_at))
         FILTER (WHERE e.claimed_at IS NOT NULL AND e.released_at IS NOT NULL AND NOT (e.callback_receipt ? 'platformTimeout')) AS p95_confirmed_compute_s,
       count(*) FILTER (WHERE e.callback_receipt ? 'platformTimeout') AS platform_timeouts
FROM workbench.job_execute_log e
JOIN workbench.generation_jobs j ON j.id=e.job_id
WHERE e.state IN ('succeeded','failed') AND e.updated_at >= clock_timestamp()-interval '1 hour'
GROUP BY j.source_type;
```

Use a dedicated monitoring database role with bounded query timeout; never let monitors alter queue state or application data. Monitor global/source permit configured values alongside live usage; PG transaction/connection-pool timeout and saturation, unknown submission age against runtime policy, input expiration/candidate cleanup errors, asset verification lag, worker restarts. Compare provider known duration (2–6 minutes is user planning assumption) with actual receipt timing; provider outage does not authorize early release; platform final cutoff revokes logical authorization without assuming physical stop. The current 4 Pods × (API+two Worker pools) must fit corporate PG connection budget plus rollout surge. Alert on sustained queue age above agreed capacity, not on one ordinary six-minute task.

Local TLS/HTTP synthetic integration and four-Pod render benchmark are documented separately. Actual central dashboards, enterprise alert routing, production ingress access-log policy, company PG roles and retention are release gates. No extra queue technology or observability service is required in the seven-AP architecture.

## Callback mode and Prompt Check

The shared PG permit is held for unknown granted compute through the fixed final cutoff; thereafter logical authorization expires, not proof of physical stop. Aggregate replica
snapshots using MAX (shared ledger), not SUM. Track source-scoped claim, BUSY, terminal
callback and reconciliation outcomes; no request payloads, storage keys or IDs as
metric labels. For safe recovery see the current Image2CAD and Text2CAD runbooks.
Text Prompt Check has its own four-inflight limit, 300-second total deadline, and
no generation permit or PG connection while waiting. Instrument saturation,
timeouts, question/confirm/passed, stale or invalid conversation receipts, and bounded expiry/GC independently of generation queue metrics. Never log full conversations or provider feedback.

A historical synthetic database benchmark (2026-12-23, PG16, 1CPU/512MiB,
100,010 attempts, 10 active) measured a filtered active/window row query at
0.074ms vs 55.882ms full aggregation. Those timings do **not** represent the
current durable dispatch-window algorithm, or production RPS. Verify current
query plans, row widths, locks and pool limits with the real deployment corpus.


### 生成派送上限與卡住任務的安全處理（2026-12-29）

正式生成派送（Image/Video 與 Text 分開配置）：`workbench.common_configs` 的 `job_policy` 下 Image/Video：`image_video_max_dispatch_retries=3`、`image_video_dispatch_retry_base_seconds=30`、`image_video_dispatch_retry_max_seconds=90`；Text：`text_max_dispatch_retries=1`、`text_dispatch_retry_base_seconds=60`、`text_dispatch_retry_max_seconds=60`。 僅未取得 PG claim 的 BUSY 或逾期未授權派送可重派；Image/Video Image/Video 初次加三次最多四次 execute；Text 初次加一次最多兩次 execute，退避預設 30/60/90 秒（線性、無抖動，尊重較長的 retryAfterSeconds），Worker 空閒掃描每 60 秒。逾限以 DISPATCH_RETRY_EXHAUSTED 終止、原子釋放暫佔名額、失敗 staging 資產不發布；明確不可重試的 HTTP／業務 400/401/403/404/405/413/415/422 未授權時直接 DISPATCH_REJECTED。未授權舊 claim 拒絕；已授權的任何異常不得再次 execute 或盲目釋放，僅核對精確 receipt 或等待權威回呼。手動 retry 同 Job 新 attempt，自動計數歸零。正常排隊不增加次數；沒有新增表、欄位或外部 wire 變更。

查看真實 DB：

```sql
SELECT scope,max_active,worker_max_active,admission_open,cooldown_until FROM workbench.job_runtime_config;
SELECT config_key,config_value,is_active FROM workbench.common_configs WHERE config_group='job_policy';
SELECT j.source_type,e.id AS request_id,e.job_id,e.state,e.dispatch_retry_count,e.dispatch_id,e.execution_id,e.claimed_at,e.released_at,e.due_at FROM workbench.job_execute_log e JOIN workbench.generation_jobs j ON j.id=e.job_id WHERE e.state IN ('queued','dispatching','running','verifying') ORDER BY e.due_at;
```

緊急止血：授權運維透過現有 runtime/update 將受影響來源的 admissionOpen=false，停止新任務領取（既有已預佔的 dispatch 最遲依 45 秒窗口收斂；已 claim 任務不中斷）；檢查並修正上游後恢復。不可直接 UPDATE running=failed 或清除 execution_id；已授權者確認同一 execution 的推理與寫入都停止、檢查 receipt 後使用既有 v24_reconcile。配額下調只停止新 admission，不取消在途。

#### DBA 設定與現行派送順序

不需要資料庫 migration。新 key 若不存在則預設 3；若希望 DB 明確顯示並透過 DBA 管理，可先新增一筆（已存在就保留原值）：

```sql
INSERT INTO workbench.common_configs(id,config_group,config_key,config_value,updated_by)
VALUES(gen_random_uuid(),'job_policy','max_dispatch_retries','3'::jsonb,'dba')
ON CONFLICT(config_group,config_key) DO NOTHING;
```

有效值 0–10；0 代表只有首次派送。降低上限對下一次未授權重派生效，不中斷已授權任務。以下是程式現行設定，請以部署 DB 實際資料為準：

| 配置 | 基準值 | 資料來源 |
|---|---:|---|
| 所有來源執行上限 | 4 | job_runtime_config / global.max_active |
| Image/Video 執行上限 | 2 | job_runtime_config / image_video.max_active |
| 每 Image Worker 執行上限 | 2 | job_runtime_config / image_video.worker_max_active |
| Text 執行上限 | 2 | job_runtime_config / text.max_active |
| 無工作時 Worker 檢查周期 | 60 s | Worker runtime |
| execute HTTP 整體期限 / claim 窗口 | 40 / 45 s | Worker runtime |
| Worker lease / heartbeat | 240 / 30 s | Worker runtime |
| 首次後最大重派數 | 3 | common_configs / job_policy.max_dispatch_retries |
| 退避 | 5–60 s | common_configs / job_policy |
| 生成／交付／確認寬限 | Image 600s / Text 1800s / 120s / 60s | AP timeout env；claim 快照 |

```mermaid
flowchart TD
    Q[queued：等待名額，不計重試] --> A[PG 原子領取並配置 dispatchId]
    A --> E[execute 短請求，供應商先 claim]
    E -->|明確拒絕且未 claim| F[failed：釋放平台邏輯名額]
    E -->|BUSY 或過期未 claim| B{還有重派額度？}
    B -->|有| Q
    B -->|無| F
    E -->|PG 已授權| R[running：不再 execute]
    R -->|無有效 callback| C[只讀取精確 MinIO receipt，不重新推理]
    C -->|首次無結果| G[固定期限+60s 最後一次對帳]
    G -->|仍無有效結果| F
    G -->|有效成功| V
    G -->|有效失敗| F
    R -->|終態 failed／確認停止| F
    R -->|succeeded| V[釋放算力名額，驗證交付]
    V -->|資料完整| P[pending_review]
    V -->|不合法／120秒驗證逾時| F
    F -->|使用者手動重試| N[同 Job 新 attempt，重派計數歸零]
    N --> Q
```

ID：job_id 對應使用者任務；job_execute_log.id 是供應商 requestId（手動重試才新增）；dispatch_id 每次派送更新；execution_id 由供應商申請 claim 時建立並固定；admission_worker_id 由 Worker 進程啟動時生成；lease_token 每次 PG 領取／接管生成，不傳給供應商。已授權的同 execution 未終止不能靠 Worker lease 恢復而重派。


### 2026-12-30 平台逾時兜底

12/30 現行 Workbench 自身終止契約（Image/Video 與 Text 共用）：正式 claim 時以 PG 時鐘固定 generationDeadlineAt，Image/Video 預設 600 秒、Text 1800 秒（common_configs.job_policy.image_generation_timeout_seconds／text_generation_timeout_seconds）；排隊、BUSY、execute HTTP 不計。delivering 不延長期限，最多為 min(原期限, delivering 時間+delivery_timeout_seconds（預設120）)。首次到 deadline 查精確 receipt，缺失／不合法到固定 deadline+reconcile_grace_seconds（預設60） 再查一次（單次讀取整體10秒；Worker 掃描、PG/儲存中斷或重啟可能造成延後）。有效終態依原流程；最終仍無有效 receipt，PG 鎖下原子 failed、釋放 Workbench 邏輯名額、清 lease/due_at、discard staging 資產、記錄 callback_receipt.platformTimeout；GENERATION_TIMEOUT（未 release）或 DELIVERY_TIMEOUT（已 release）。成功回呼後交付驗證沿用 claim 快照中的 delivery_timeout_seconds（預設120秒）。禁止逾時終態後任何 stale callback/claim 更改結果；手動 retry 建立新 attempt 和獨立資產路徑。服務仍應在自己的硬截止停止推理及寫檔，Workbench 兜底僅撤銷平台授權，不能證明遠端物理 GPU/API call 已停止；Image 本地每 Pod 原子鎖，Text 實際 API key 容量節制依 provider。晚到匹配的終態 callback 對舊模型及七視角嘗試即時精確刪除（5 秒預算，失敗以原 file_ops 兜底），無 callback 則每日 GC 依 existing orphan grace 清理並於 receipt retention 窗口重新檢查同一組 keys；逾窗口若晚到 callback 仍可重登。receipt 依既有 retention 保存。無新增表欄位、無外部 wire 變更。
