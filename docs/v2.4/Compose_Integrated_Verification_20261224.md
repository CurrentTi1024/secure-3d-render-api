# V2.4 Compose local end-to-end acceptance · 2026-12-24

**Result:** PASS on two disposable isolated configurations. This proves the actual V2.4 browser ⇄ gateway ⇄ API ⇄ the two independent Worker processes ⇄ PostgreSQL/MinIO/Render contracts agree. Synthetic upstreams supply deterministic geometry and masks; this is not qualification of the real AI providers, company SSO, company networks/TLS, or K8s deployment.

## Executed evidence

| Configuration | Actual deployment | Browser requests | Result |
|---|---|---:|---|
| Local storage | All five application services + PostgreSQL 16 + MinIO + completed one-shot Alembic/fixture bootstrap + two private synthetic providers | 82 canonical same-origin POST | 12 checkpoints, 29.149 s, PASS |
| External storage stand-ins | Five application services + two private synthetic providers; separate PostgreSQL and MinIO containers managed outside application Compose, exact same application images, no Compose PG/MinIO services started | 93 canonical same-origin POST | 13 checkpoints, 30.776 s, PASS |
| Accepted receipt replay | Actual external-mode API; previously saved browser Text request replayed with original durable requestId and original payload | Same job ID and exactly one matching job | PASS |

Both product runs used actual Chromium at the Windows host RFC1918 LAN IP, not a Vite proxy or mocked browser response. The public URL used a narrow, opt-in **synthetic-only** Windows TCP relay to the Docker Web port because Docker Desktop's direct published LAN bind was unreachable (loopback health worked, direct LAN IP timed out). The relay verified gateway liveness and explicit synthetic marker before binding the specified LAN IP. No firewall settings were modified. Another physical LAN device was not independently tested. Both disposable projects, volumes, networks, and relay listeners were removed after acceptance; tested URLs are not a continuously running service.

All successful tests: no page JavaScript errors, no model/ZIP/octet-stream binary delivered to browser, no off-origin browser API requests; anonymous API calls rejected and private callback, generation and Render routes not exposed by Web gateway. No actual corporate credentials or files were used.

### Matrix

- Explicit synthetic nonadministrator login accepts only the configured random token, memory-only, reload returns login gate, no token storage; native application identity adapter + PG roster used.
- Text Prompt Check rejects poor prompt, shows editable feedback and reduced-motion-supported animation, no Job on rejection; detailed prompt queues fixed URDF ZIP; actual text Worker callback and durable receipt produce seven PNG views; protected preview/save; real VTK Render hinge pose, overwrite.
- Actual browser upload + SHA-256 on nonsecure LAN, segmented synthetic image, image/video Worker executes callback/receipt; seven PNG views, GLB model dimensions edited and saved with real VTK Render.
- Chromium MP4 upload and frame capture, real FFprobe timing and matching 20 frames, 16 selected masks, stale mask revision rejected, worker callback, seven previews, discard.
- Mixed generated GLB + URDF assembly saved and reopened via native Render, real PG/MinIO storage.
- Synthetic Text provider fails first execution, durable retry uses same Job ID and increments attempt to 2; exact retry replay returns same attempt. Accepted browser Text request exact replay independently returned same job and one list record.
- External-mode extra regression: actual browser-authored GLB import and seven previews, soft deletion hides asset and denies preview, library list/facets shape and denial of unlisted models for member. No unauthorized admin upload; earlier native suite covers admin behavior.

### Real cross-repo defects found and fixed

1. HTTP LAN browsers lack `crypto.randomUUID` and `crypto.subtle` on insecure contexts: cryptographic UUID fallback uses `getRandomValues` and audited SHA-256 implementation, no Math.random.
2. Nginx BusyBox health probe `localhost` resolves IPv6 although listener is IPv4; corrected internal health probe only.
3. Browser actual `selection` application/json Blob carries multipart filename, old API parser rejected it. Accepted only JSON selection metadata, ignoring untrusted filename; other metadata filename restrictions, duplicate, bounds and schema retained. Regression test exercises real browser encoding.
4. API LAN origin is accepted only in explicit synthetic fixture mode; production HTTPS remains required. Public and bind addresses are distinct.

### Environment / image fidelity

Windows Docker Desktop Linux engine 29.6.2, Compose 5.3.1, 12 logical CPUs, 16.67 GB Docker VM. CPU Render 1 CPU / 2 GiB, no GPU. Actual Web built with default Node 24 Bookworm Slim, runtime Nginx 1.28 Alpine; cached Node 22 build also verified before final default build. PG image `postgres:16` digest `sha256:a58e0deb74f7f4e9241cabc21dc18b9ba9d1e6d311fe099edbfd52fc8692c811`. Exact official MinIO release image pull failed with registry HTTP 401. Used local actual MinIO source-built `workshop-v2-minio:2025-10-15`, binary identifies DEVELOPMENT.GOGET / go1.24.13, digest `sha256:c2b6f65ddd3b4e7fd89c180a9fbbbe5f14848fb8864ac68c74f4033e68b84231`. Real S3 protocol was verified but not exact official release identity. Current company external-store template excludes both storage and fixture profiles (exactly five application services) and requires external TLS and deployment identity; no real company store was contacted.

Latest local-tested app images at build time: API manifest `sha256:ba07fd9b38f83113f14e9d24f6602392e55f454778279b56f645f18c32703d7f`, Render manifest `sha256:324ce460d8b5fcedcac9ff4af86a7ed2cafb6cd872c2520b9e8d5f4ab483edb4`, Web manifest `sha256:90a8764dd818653da83bcf1aa7cd9dca8e045028000ae6746ee61bd3601e89a3`. These are local built images, not pushed image tags.

## Reproduction

See the deployment Compose guide and `tests/compose/acceptance.mjs` for complete executable test. Supply `WORKSHOP_COMPOSE_FIXTURE=1`, `WORKSHOP_E2E_ORIGIN` (actual configured private LAN HTTP origin), `WORKSHOP_FIXTURE_TOKEN` (random synthetic fixture token, separately supplied), `WORKSHOP_E2E_FRONTEND` (frontend checkout with playwright-core installed), `WORKSHOP_E2E_VIDEO` (synthetic MP4 path, e.g. generate 20 frames at 25fps in API container via FFmpeg), optional `WORKSHOP_E2E_REPORT` and `WORKSHOP_E2E_SCREENSHOT`. Do not target production/company. The helper `tests/compose/windows-fixture-lan-relay.mjs` is optional only for Windows desktop whose Docker published port cannot reach its LAN IP; never use with nonfixture credentials. The harness includes the exact accepted-Text replay assertion for future reruns (separately executed on the successful external stack during this run).

These timings represent small deterministic synthetic inputs and not provider latency, service throughput, or production SLA. Review the independent native and browser regression gates and deployment runbook before deploying real service integrations.

### Final independent full API regression

After both Compose projects/relays were removed, the exact API source `835eaf990617b1c381412788a5ed64d2aacae221` and Render `4203b0395da4cfd77d0b68c301ebdcf728cb8534` passed **299/299 in 190.49 seconds**, zero failures/errors/skips (one existing Starlette TestClient deprecation warning). The fresh disposable PG16/MinIO/Linux CPU VTK containers all had OOM=false and were removed. Eight new browser Blob metadata tests are included in the full gate. This is functional regression, not production capacity qualification. See [sanitized machine evidence](Workshop_V2.4_Compose_Verification_20261224.json).


## 2026-12-24 晚間：Image2CAD / Text2CAD 專項 Mock 聯調

### 實測結果

- 以 V2.4 契約（非舊版規格）測試最新三倉：API `9125a7fadf23643cf15cf3a030b0398fa9c1ee99`（僅測試變動，正式執行程式與 `a5bf346` 相同）、Web `1829b881`、Render `4203b039`。
- Windows 實機 Docker Compose：Web/Backend/兩個 Worker/Render/PG16/MinIO 皆為實際服務，僅兩個 AI provider 和官方身分驗證替身為合成 Mock；無公司私有資料、憑證、真實 AI 或 GPU 推論。
- 初次獨立測試：13 個瀏覽器流程檢查、93 次同源 POST、24 條額外 HTTP 檢查，24.491 秒，全部通過。
- 修正版 Mock 同一組服務連續重跑第 1 輪：13 個流程、93 次同源 POST、27 條 HTTP 檢查，30.078 秒，全數通過；無 JS 錯誤或原始模型外洩。
- 修正版 Mock 同一組服務連續重跑第 2 輪：13 個流程、108 次同源 POST、26 條 HTTP 檢查，30.116 秒，全數通過；無 JS 錯誤或原始模型外洩。
- Image：照片上傳、SHA/Mask、生成 callback/receipt、七視角、尺寸修改/覆蓋。Video：20 真實 FFprobe 幀、16 張 mask、revision fencing、七視角、廢棄。Text：檢查不合格不建 job；通過固定 URDF ZIP，七視角、關節調整和儲存；GLB/URDF 混合組裝與重新開啟、同 job 重試及重送冪等均通過。
- 真實瀏覽器額外驗證 Prompt Check 10.368 秒：動畫持續、禁止重複提交、未通過須修改描述才可再送；模擬 HTTP 503 時回到可操作狀態，保留原文，無 job 建立。
- Image2CAD 契約檢查：14 POST、40 schemas、46 examples、10 negative payloads；Text2CAD：9 POST、25 schemas、33 examples、18 negative payloads，均通過。

### 發現與修正（僅測試程式，不改正式服務轉接契約）

1. 原合成 Image2CAD mock 允許同 Pod 兩個生成任務。改為一個生成 slot，Text fixture 保留本身測試資源上限；確定性併發測試確認第二筆 BUSY（沒有 executionId/claim），原工作執行時分割及健康檢查仍可用，釋放後新 dispatch 被接受。
2. 原 Text fixture 的 fail-once 為整個進程一次，第二次 E2E 無法重現。加上受限 run nonce，兩次獨立驗收均實際失敗後同 job attempt 2 成功，不需重啟 provider。
3. 第一輪完整 API gate 298/299：Windows 負載下立即 disconnect 與 25ms 測試 deadline 競爭。分離立即 disconnect、真正超時、事件同步取消，不調整正式 timeout；上傳邊界測試連續 10 輪共 40/40 通過。Fixture 測試在含 FFmpeg/FFprobe 的 Docker 環境 6/6 全通過。

### 對接同事時的必要驗收

- 先測 Image segment / Video upload、segment、propagate、masks、close；多 Pod 的 videoId/revision 是否能路由回正確 session，不能把單機記憶體狀態視為 K8s 全服務共用。
- 同一個 Image2CAD Pod 只接一筆生成；忙碌回 `code=0,state=busy`、正確 requestId/dispatchId、不產生 executionId 或 claim；已 claim 的 transport error 不得假裝 BUSY。實際 Pod 與 API key 容量依 PG runtime config 調整，不寫死 4 個。
- claim 必須在模型生成開始前獲授權；callback 包含相同 requestId/dispatchId/executionId，標準 canonical JSON hash；模型與七張 PNG 上傳至指定 MinIO key，receipt 含 bytes、contentType、SHA-256，最後才回呼完成；確認晚到、重複、遺失、錯誤 manifest 都受控。
- Text Prompt Check 先判定 passed；不足回 feedback，絕不建立生成 job；通過後才生成 URDF。檢查較長時展示等待狀態，服務不可用可復原。真實 provider 延遲、公司 TLS/gateway、正式 SSO、K8s Pod 負載及實際 AI 生成結果仍須實機聯調，不能由 Mock 取代。

**完整回歸最終驗收：299/299 通過，206.62 秒，零失敗／錯誤／跳過；三個隔離容器 OOM=false 並已清理。** 仍有既有 Starlette TestClient deprecation warning，不影響本次功能；獨立新 Mock 聯調堆疊已清理，給使用者驗證的原本合成測試站保留。


## 2026-12-25：真實服務聯調前補強

| 驗收 | 實測結果 |
|---|---|
| V2.4 Callback 配額競爭 | 75 隊／輪、Image/Text 各四個邏輯 Worker、八個獨立 PG engine/pool，10/10 輪通過；共建立 750 筆隔離合成工作 |
| 全域及來源額度 | 全域 4、Image 3、Text 2，任何競爭次序均不超發；Text 不受每 Worker 額度所限 |
| 縮容與回呼 | grant 不釋放額度、同 execution 回呼幂等、競爭 execution 被拒；釋放後仍計入 rolling starts；全域 4→2 不驅逐工作且限流正確 |
| Prompt Check 長等待 | Mock 延遲 60 秒：實際 60.409s，HTTP 200 + code 0、品質不通過，動畫與防重仍有效，修改後才可重送 |
| Prompt Check 逾時 | Mock 延遲 80 秒：實際 75.369s，HTTP 504 + code 504；保留描述、恢復按鈕、未建立生成工作 |
| 完整 API 回歸 | 300/300，162.68s，零失敗／錯誤／跳過；隔離 PG16、MinIO、CPU VTK 容器 OOM=false 且已清理 |

配額測試執行實際 PostgreSQL 與 V2.4 callback 狀態機，模型／儲存使用測試替身，並非四台實際 AI Pod 的推論效能測試。長等待由真實 Chromium、Nginx、API、兩 Worker、Render、PG、MinIO 的另一組隔離 Compose 與合成 provider 驗證，啟動後同時執行兩個檢查，兩個請求皆只送一次、無生成 job。原使用者測試站不受影響。

重現長等待：在明確合成 fixture 環境中使用與 acceptance.mjs 相同的 `WORKSHOP_COMPOSE_FIXTURE`、`WORKSHOP_E2E_ORIGIN`、`WORKSHOP_E2E_FRONTEND`、`WORKSHOP_FIXTURE_TOKEN`，執行 `node tests/compose/prompt-check-long.mjs`。故障指令僅存在合成 provider，不是正式服務 prompt。

### 同事聯調上線清單

1. 在公司測試環境填寫 `.env.company.example` 所列的 `IMAGE_CAD_URL`、`TEXT_CAD_URL`、`TEXT_CAD_PROMPT_CHECK_URL` 為各自服務的核准 HTTPS origin（不附 API 路徑），兩個 `*_CAD_PROTOCOL=callback_v24`，確認 PG source 設定相同。根憑證與 MinIO/PG/身分憑證只在公司核准的 Secret 管理系統配置。新部署不使用 legacy receipt、不要開啟 fixture profile。遷移舊資料則按兩份 runbook drain/close/switch。
2. 逐一確認 API、Render、兩 Worker readiness、正式 gateway 的圖片/影片代理，以及獨立 callback 私有 ingress；按當時的 CIDR 邊界驗收。2026-12-26 起現行應用認證改為 X-API-Key + X-Provider-Source；舊 CIDR 測試證據不證明新版安全性，依現行 API 契約另行驗收。禁止公網或給瀏覽器 callback/模型金鑰。注意 API readiness 只證明平台與 PG 協定設定就緒，不能當成上游 AI 或模型容量已正常的證明。
3. 先做一筆合成照片分割、一筆合成影片（跨不同 Pod 的 session/revision）、一筆 Text 品質拒絕、一筆通過並生成 URDF；再測負載、BUSY、重複回呼與 Pod 停機後 receipt 恢復；七張 PNG、GLB/URDF 與 SHA/bytes 必須對上指定的 MinIO keys。連線失敗不自動釋放未確認的執行；正式驗收由實際服務提供可稽核證據。
4. 真實服務的完整接口與時序以 Image2CAD_API_v2.4.md、Text2CAD_API_v2.4.md 及對應 OpenAPI JSON 為準。不得將 Mock 的 60s 或合成小模型測速當作真實生成 SLA。尚待提供實際公司測試端點、簽核的 ingress/憑證、模型輸出與容量資料。


## 2026-12-25：Prompt Check 五分鐘可配置期限

- API 預設 300s；指定 `job/text-create` Gateway 預設 360s；前端 runtime 預設 390s。三個環境變數各自可配置，後兩者留空自動派生 API+60、Gateway+30；依範圍及先後關係 fail closed。普通 route 180s 不變；API 啟動時限制 1–900s，API 關機 drain 預設 420s。
- FE 59/59 單測，TypeScript、build、Text 品質/手機桌面介面與 18 實際瀏覽器語系通過；等待文字與 beforeunload 提醒僅檢查中有效。Nginx 實際啟動驗證 300/360/390、改 420 自動派生 420/480/510，以及錯誤順序拒絕啟動和私有路由仍不可達。
- 第一次 295s/310s 故障注入：API 實際 295.058s HTTP200 與 300.041s HTTP504，但 Windows fixture-only LAN relay 固定 180s 導致 Nginx 499。修正 relay 讀已證實為合成站的 public runtime UI timeout+15s，最少180s、最多1515s，32 連線限制維持。這不是正式部署代理。
- 第二次以真實 Chromium→修正 relay→Nginx→API→延遲合成 provider：295 秒指令 **295.489s HTTP200 code0**（品質不通過），310秒指令 **300.260s HTTP504 code504**，兩筆各只送一次且未建立 Job；描述保留、動畫持續、按鈕正確開關。 mock latency 不代表正式 AI 時間。
- 修正後完整三倉瀏覽器 13/13 流程、93 同源 POST、24 額外 HTTP 檢查、23.401 秒，零 JS 錯誤或原始模型外洩。完整 API gate 311/311，173.53 秒，零失敗/跳過，隔離 PG/MinIO/VTK OOM=false；local/company Compose 模板均通過。
- 先前提供的使用者合成測試站保持不動，兩組驗證資源皆已清理。公司正式外部 Ingress 仍需依配置同步等待與 drain。


## 2026-12-25：PG 連線池各 AP 獨立環境變數

- API/Worker 使用 SQLAlchemy AsyncEngine + asyncpg，無 Pgpool、自製池或 schema migration。預設 API 4+2、Image 2+1、Text 2+1 保持不變，三 AP 以獨立 env 配置，非法值拒絕啟動。兩種 Compose 服務圖的獨立覆蓋解析驗證通過，Web/Render 沒有 PG pool 欄位。K8s 範例每 container 有獨立 env。
- 11/11 新測試實際通過。隔離 PostgreSQL 的 pool 1+1 持有兩個不同 backend PID，第三筆耗盡池時依測試 timeout 拒絕，兩個 checkout 歸還後 overflow 收回、常用池保持一條，後續 SELECT 正常，並在 finally dispose。
- 真實 Compose AP 個別設置 API 3+1、Image Worker 1+1、Text Worker 2+0，從各自 container 建立 SQLAlchemy engine 讀實際 config，size/overflow 皆正確；原生 PostgreSQL/MinIO/Render/兩合成 provider 搭配 FE 的完整瀏覽器 13/13 流程、93 次 API POST、24 HTTP 檢查，22.464s 全通過，零 JS 錯誤/原始模型外洩。已清理本次資源。
- 完整 API release gate **322/322 通過，168.25s**，零失敗、錯誤、跳過，隔離 PG/MinIO/Render OOM=false。既有 TestClient deprecation warning 非新錯誤。這是功能與設定回歸，不是正式公司 PG throughput/latency SLA。
- 估算方法與 per-AP 配置參見 [部署指南](../../deploy/v2.4/README.md)；依實際 transaction RPS×耗時和池等待調整，容量總數為各 role 副本數×process數×(pool_size+overflow)，預留 rollout 與其他 DB clients。
