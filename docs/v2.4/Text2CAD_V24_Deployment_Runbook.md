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

Persist every accepted prompt/options in PG and retain for authorized retry; no media expiry applies to Text. Source callback retries use exact event identity; unknown granted jobs retain quota. On prolonged callback loss, the Text worker reads only the assigned receipt. Authorized operations recovery (verified stop of compute AND all writes, receipt first):
python -m workshop_api.v24_reconcile --source-scope text --request-id <attempt-uuid> --dispatch-id <dispatch-uuid> --execution-id <execution-uuid> --operator <verified-id> --evidence-id <incident-reference> --confirmed-compute-and-writes-stopped

Do not execute this CLI merely because a Pod restarted or HTTP timed out. Existing Image shutdown, monitoring, protected preview deployment order, and external production security gates remain applicable.

## Prompt Check（V2.4 新增）

新 Text 任務固定 URDF ZIP。平台設定 `TEXT_CAD_PROMPT_CHECK_URL` 對應可信私網 Text2CAD origin，且新任務必須使用 TEXT_CAD_PROTOCOL=callback_v24；未配置、不可用或仍 receipt_v23 時新 Text 任務 fail closed，原已受理精確重放保留。開放前驗證真實上游 prompt-check 及 execute，設定整體期限 300s、Gateway text-create route ≥360s、前端390s；檢查持有獨立有界 HTTP pool，不持有 PG connection 或生成 permit。每輪由前端送完整 messages，平台驗證短期對話與歷史摘要後才呼叫無狀態私網服務；question/confirm 只回 code0 stage/feedback，不建立 Job。僅可信 confirm+Y+passed 原子建立 Job。關閉 Text admission、排空在途舊品質檢查及舊 Text 佇列、執行 migration0009，並同步發布前端、API、Text2CAD upstream 新契約後再啟用，避免混用舊單次 PromptCheck 及 feedback 陣列。舊 GLB 受理資料保留原格式，不重寫歷史收據；逾期未完成對話需重新開始。正式聯調未完成不宣稱上線。

### Prompt Check 超時環境變數（V2.4 現行）

| 變數（秒） | 預設 | 可配置範圍 |
|---|---:|---|
| `WORKSHOP_PROMPT_CHECK_TIMEOUT_SECONDS` | 300 | 1–900；API 單調硬期限，包含上游 connect/read |
| `WORKSHOP_PROMPT_CHECK_GATEWAY_TIMEOUT_SECONDS` | API + 60 = 360 | 1–1200，至少 API + 30；僅 `POST /api/workbench/v1/job/text-create` |
| `WORKSHOP_PROMPT_CHECK_FRONTEND_TIMEOUT_SECONDS` | Gateway + 30 = 390 | 1–1500，至少 Gateway + 15；Nginx runtime-config，無需重新建置 |

在 Compose 的 `.env` 可只修改第一個值，另外兩個留空自動派生；`docker compose up -d --force-recreate api web` 讓更新值生效。公司 K8s 須同步變更 API/Web 環境變數及該路由外部 Ingress 等待設定，逐步排空現行請求再重啟。網站自行整合前端可使用 `VITE_WORKSHOP_PROMPT_CHECK_FRONTEND_TIMEOUT_SECONDS`（Vite build/dev fallback），正式 runtime config 優先。無全域放寬其他 route 的 HTTP deadline。等待中顯示不可重新整理或離開的提醒，並在瀏覽器 reload/close 前顯示原生離開確認，期間無 DB 連線或生成 permit 等待；超時仍 fail closed，不建立生成 job。

API 的 Docker `WORKSHOP_API_STOP_GRACE_PERIOD` 預設 `420s`；K8s 範例 `terminationGracePeriodSeconds: 420`。如調高 300s provider deadline，請同步保留 API 關機緩衝，且先停止接新請求再 drain；意外斷線仍只能以同 requestId 重試或查既有 Job，不可繞過 Prompt Check。
