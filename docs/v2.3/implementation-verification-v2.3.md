# Workshop V2.3 implementation verification

2026-12-23 · Windows 本機隔離驗收。**此為 production-oriented release candidate，並非正式企業 PROD 放行。** 正式上游和目標環境未驗證的項目不以 fake service 補作成功證據。

## 1. 來源與設計

- 三倉 feature branch: feat/workshop-production-v23；均由各自遠端 main 與先前已驗證隔離提交衍生。
- Image2CAD V2.3：14 POST（A 6 / B 2 / C 6），146 契約與刻意負例通過，OpenAPI 3.1 驗證通過。這是結構/參考契約，不是對端 HTTP 或 AI 成品質量實測。
- 工作台 19 additional POST；實際 first-party 25 route 集合一致，全 POST。
- Final nine-table PG DDL SHA256: 5d6ab7a6a682c568661b67b46a45c6d28da0d860fd93aa9c34b61b78644da356。43 frozen SQL statements in Alembic。無新 MQ/額外業務表。參見 ERD、狀態機、API 與 architecture-conformance。
- 七 AP：前端 / Backend / Image2CAD Worker / Text2CAD Worker / Render / Image2CAD Service / Text2CAD Service。前三倉交付只包含前端、工作台 backend/worker、Render；真正兩個 AI producer 是其他服務，不替代、不捏造。

## 2. 實際測試範圍

| 模組 | 真實結果 / 規格 | 邊界 |
|---|---|---|
| PG / Alembic | PostgreSQL 16.16，SQLAlchemy 2.0.59 + asyncpg 0.32.0 + Alembic 1.20.1。原 migration 11 項 pass；新增 roster CAS、admin audit、legacy preflight 真 PG 測試亦通過。 | 原 prod projects 遷移需目標實際盤點、映射/對帳；不能拿隔離資料宣稱遷移企業舊庫。 |
| Job / Worker | 8 個真 PG regressions（75 隊 / 4 Pod 的 8 Worker identities，global/source cap、開始窗口、lease takeover、unknown、huge progress/slow upstream、幂等）。 | AI upstream deterministic fake；真模型的 exact replay 保留期限及 GPU release 需證明。 |
| Storage / API boundary | 真 MinIO conditional PUT、同內容回放、衝突、readback，late timeout owned stream，strict scoped listing。真 API 25 routes 契約比對。 | 私有 MinIO 目標 cert/IAM/conditional 能力需獨立驗證。 |
| Creation / overwrite | 真 PG+MinIO：owner/fence/lease、ACK 遺失、重送、cancel、expired、24h horizon、retired max16、準確回收、合法 team/vendor slug create/ops。14 平台測試通過（render transport substitute for most metadata cases）。 | 真公司物件延遲/網路故障仍需驗證。 |
| 真原生 pipeline | Windows CPU VTK + PG + MinIO：GLB、原生 URDF、GLB visual ZIP/7z；8 種惡意檔案拒絕，關節/range、1.25x校準、非等比拒絕、六 PNG、掛载、pin、soft delete 來源仍可重開／覆寫。 | 無官方生成模型；使用合成無敏感資料測試。 |
| 真高面場景 | 1,280,000 + 999,698 = 2,279,698 原始面：代理≤1M、完整原始 SHA、1.1×校準 metadata，精確 pick/measure 超限拒絕；JSON + 兩個原始依賴，無強制 merged GLB，六 PNG、soft delete/reopen/overwrite。Windows CPU VTK 真 backend 67.55s 完整流程通過。 | 冷代理非即時；正式多 Pod cache 是性能放行事項。 |
| 真影片解碼 | Linux Docker FFmpeg/FFprobe 本地無網路，MP4/WebM 各16真 VFR，非零首 PTS+3s、相對時間對應成功、1微秒錯誤拒絕、旋轉 metadata、多軌、破損、超 duration、超像素、惡意 playlist 422。 | 旋轉影片正式服務約定未定版前拒絕，不能 silently 錯位；真官方 model segmentation/browser mediaTime 待聯調。 |
| Frontend | TypeScript/build/prettier，31 unit，4 Chrome synthetic（契約、editor、workspace、18 locale including RTL）。真 Chrome→Vite→API→PG/MinIO/VTK：GLB匯入、預覽、校準、組裝；URDF關節 edit/save/reopen。 | 無實際官網 SSO/報名、不用真參賽者。完整全頁像素比對與最後目標設備需再驗。 |
| Render | 103 渲染與 proxy 等單元/回歸全部 pass，Ruff pass。六款 vendor native URDF 實測精確六 PNG 與關節；Docker nonroot CPU 1C/1GiB。 | 不允許 proxy 精確量測；跨副本 cold cache 與更高原始 bytes 仍 release gate。 |

## 3. 實測 CPU 容量與產品限制

硬體：Windows Intel i5-12400F（6C/12T）、31.82GiB RAM、RTX 4070 12GiB（本輪 **CPU render**，非 GPU）；容器 Linux Mesa llvmpipe。Synthetic 999,698 triangles。具體 benchmark scripts/results 在 Render repo 的 docs/v23-four-pod-capacity.md 和 benchmarks/ 對應檔案。

### 4 Pod × 1 CPU / 1 GiB (真 Docker)

| 工況 | 實測 | 產品結論 |
|---|---|---|
| 原 inflight=3、4 RPS | 36/48 成功，503/連線中斷；3/4 Pod OOMKilled | P0，禁止正式使用原預設。 |
| 改 inflight=1，2 RPS 短測 | 24/24，P95 1.108s，峰值588MiB | 初步安全，不可當長穩 SLA。 |
| 改 inflight=1，4 RPS 短測 | 25/48 成功，23受控503，無 OOM | 按容量拒絕，前端不可重疊 frame/save，需 coalesce。 |
| warm 2 distinct models 2M→1M display，1 RPS 60s | 60/60，P95 1.509s，峰值556MiB，無 OOM | 目前實際證明的保守持續零拒絕負載。 |
| 同場景 2 RPS 90s | 152/180，28受控503，P95 2.664s（成功），峰值580MiB，無 OOM | 2 RPS 不能當零拒絕容量；可作背壓邊界。 |

單 Pod 1.5M static→750k proxy：cold 約6.3s、warm P95 .933s。兩個不同百萬面→約1M display cold 7.4s、warm P95 1.10s；三個同百萬面→約1M display cold4.57s、warm P95 .585s。這些是每場景短樣本，不代表整批流量 P95。

容量公式（估算）：
- RPS_demand = 75 × 活躍隊伍比例 × 每隊同時編輯人數 × 每位使用者有效 render request/sec。
- 例：75 × 5% × 2 × 0.2 = 1.5 RPS；若 10% 活躍則 3 RPS。請用實際前端 coalescing、畫面停留時間和峰值驗證，不把所有註冊者當同時操作。
- Capacity ≈ (allocated CPU cores × 0.6 headroom utilization) / measured core-s per success. 在90s mixed overhead 測試約1.574 core-s/success：4實際可用 cores→1.53 RPS；若 Pod CPU request只有0.1、四Pod保底僅0.4 cores→0.153 RPS。limit1不等於保證1 core。目標先以 **1 RPS sustained** 為保守已測基線；若需要2–3 RPS，應提高保證 CPU 或降低每次渲染成本、共用代理快取並重新壓測。

### 面數 / 位元組 / 精度規則

- 原始靜態 GLB per-file 32 MiB，顯示來源最多1.5M 三角面；scene 原始 visible triangles 按 instance 重複計數最多3M，display <=1M。精確原檔單體1M、精確全場景1.5M，native URDF small/protected 不被代理改造。Scene files total 64MiB、accessor/texture preflight 防止只看壓縮 bytes 的 OOM。
- 每來源 i: 原始 F_i、重複 N_i、模型尺度／幾何 salience S_i，先保護原生或極小模型；其他 minimum min(F_i,max(4096,ceil(0.1*F_i)))；剩餘可見面額依 sqrt(F_i)×sqrt(clamped salience/median) 加權 water-fill，Σ_i N_i×proxy_cap_i ≤1M。稠密單模型顯示 cap750k。穩定模型尺度分配及 cap bins 避免每個 camera yaw 重算。來源 faces/texture/accessors 先檢查，proxy 記錄 approx，不提供精確量測。
- 保留原始模型；拓撲/邊界保護，含 UV/material 屬性；抽樣原面到 proxy 偏差及 bounds drift ≤原始 diagonal 0.5%。此不是嚴格 Hausdorff 最大誤差證明。
- 保存 assembly.json + pinned original dependencies 為 authoritative，超過 merged GLB exact cap 不要求產生假精確 merged GLB。六視角可標注近似顯示；模型尺寸與關節仍屬原始 metadata；rotated assembly display dimensions 為 conservative original-space envelope，不是精確全局 vertex 極值。
- 40,792,916 bytes (38.9MiB)、1.28M triangles、2048² texture 的 valid GLB，正式32MiB拒絕；隔離48MiB override單例成功，不代表全面40MB或48MiB無風險。維持32MiB until broader raw/texture/resource tests and jointly amended contract.
- Vendor native measured faces/links/controls: AgileX Nero 256,485/9/7, Unitree B1 787,407/36/12, G1 430,059/41/31, DOBOT ME6 368,132/8/6, AgileX gripper 40,928/4/1, REVO2 hand 160,700/22/6. B1+G1 protected native >1M display floor，需隔離子集或未來 per-link display-only LOD。
- **重要性能放行**：早期 process 24MiB cache 的 7–9s 冷啟動已實測；後續新增預設關閉的獨立 MinIO display proxy cache，按可信 workspace UUID + source SHA + algorithm + cap 隔離，HMAC 驗證、TLS/前綴權限、冷 fallback、非原始幾何及非歷史版本。在真實本機七個 fresh Pod TLS+STS 測試中，同 workspace 冷 7.802s → 跨 Pod 命中 1.613s，另一 workspace 相同 bytes 冷 7.825s、各有兩份獨立衍生物件；無 OOM。企業 IAM/TLS/lifecycle 與混合流量仍需放行，原始傳輸 bytes 未減少。勿把冷生成當 30fps。

## 4. 發行門檻

1. 公司官網 SSO/roster adapter、Gateway A/B/C 隔離與權限；真 Image2CAD / Text2CAD provider，真六視角及 GPU durable receipt / exact replay。
2. 公司 MinIO TLS/IAM、PG connection budgets、目標 K8s 長穩及 cold/warm mixed workload；確認 1 CPU/1GiB 的 measured safety profile、預設 inflight1。4 Pods pool max48 / rolling surge60，加監控及 migration 餘裕。
3. 舊 projects 非空時須先盤點、唯一 team mapping、資料/檔案 hash 對帳、dry-run、備份 rollback；新 API/Worker 預設切換檢查 fail closed。
4. 前端官方嵌入、真身份與報名、不下發原始 geometry、complete visual parity and localized content.
5. 本機可交付 commit 安全保全；正式 upstream 未驗收及共享 cache/目標性能未達前不合併 main。未來刪面/挖孔功能另開 feature branch。


## 5. 最終候選版整合驗收（2026-12-23 02:36 UTC+8）

- `python scripts/verify-v23-release.py`：44 passed, 0 skipped, 78.95s。以本機獨立 PostgreSQL、MinIO、最終 Linux Render Docker 執行 PostgreSQL schema、邊界、worker、平台、display contract、原生模型和高面數端到端整合；另有 1 個 Starlette TestClient/httpx deprecation warning（非測試失敗）。
- 最終 API image `workshop-api:v2.3-release-candidate` digest `sha256:4a13671a43d684b3a4d4e3a15e2a858c2746ee0d6e4294682dcceeba84d503dd`，273,000,270 bytes，UID/GID 10001，無網路 smoke import 通過（SQLAlchemy 2.0.59）。Render final image `sha256:5fe11af510cd1d13888dce7fe58f49738716a2af278a4ceb92d2f5ae1c019de5`。
- 真實 Chrome/Vite → API → PostgreSQL/MinIO → 1 CPU / 1 GiB Render Docker：兩個高面數 GLB 原始 1,280,000 + 1,008,200 = 2,288,200，單模型 frame 1.524s / 750,000 display faces，兩模型 frame 9.736s / 983,040 display faces；等待時 loading 可見、近似 badge 與精確量測停用、儲存 4.437s、重新開啟確認原始 asset revisions 與 pin.assemblyId。全程 Web API canonical POST，無 uncaught browser error。前兩次試驗出現 Chrome CDP cache eviction / 等待 timeout，調整驗證後實際成功，因此不能把 9.736s 稱為流暢正式 SLA。
- 最終前端 31/31 unit、build、Chrome editor/18 locale tests，Render 103 cases；前端 `eef9a240b66e035f6ace9186fb7432e3229f7ce1`、Render `9c0e53f2fd6492f2f99e88c6d69756d91a84a78f` 已推送 `feat/workshop-production-v23` 且遠端 SHA 一致。此分支是候選版，main 未被修改。

**仍未完成正式 PROD gate**：企業 SSO / 兩個正式 AI provider / MinIO IAM 與 K8s 實機 / 舊資料遷移 dry-run / 跨 Pod cold cache 及真實混合流量 / 官方網站及完整使用者視覺驗收。不能以測試 fake provider 或本機成功取代這些確認。GLB 裁切/挖空按需求另在後續新分支實現，不混入本候選版。
- 補跑既有共用模組回歸時，發現 legacy frame 的 5MiB response 上限被 V2.3 selection layer 擴充為 12MiB。修正為只對 canonical V2.3 frame 使用 12MiB，舊 frame 保留 5MiB；新增 2 個邊界案例。指定既有單元回歸 85 passed / 16 skipped（需 legacy PG/Render fixtures），另以真實 MinIO 重跑 atomic store 22 passed（包含競爭寫入）；這些數字與上述 44 個 V2.3 整合案例分開報告，不宣稱 legacy 全套已驗收。

- 獨立 API route/七 AP 責任交叉 review：25 平台 POST、6 Browser 直連 A POST、2 producer 私有 B；已確認最新核准路徑為 /api/v1/{feature}/{function}，而非舊 /api/{feature}/v1。Render GET health 為非業務私有 probe。Axios 只對工作台 API 附官方 Authorization，不向 A/B 轉發；原始模型只在私有服務內傳輸。
- 官方 SSO adapter 新增 5s deadline、1s admission wait、32 真實 in-flight slots，timeout 不使用舊身分；不合作取消的 verifier 無法提前釋放 slot；HTTP 連線異常不洩漏內部訊息。2 個針對性回歸通過。實際企業驗證仍須接正式 adapter。

### 追加 Linux 容器 TLS 實驗（獨立測試環境）

- 以獨立私有 Docker network、現場生成的一日測試 CA、PostgreSQL 16、MinIO 及最終候選 API/Render image，實測 Alembic migration 成功；PG `verify-full` 確認 TLS 1.3，MinIO HTTPS 以受信任 CA 驗證。
- API 與 image worker 以 UID/GID 10001、read-only root filesystem、128 MiB tmpfs、1 CPU/512 MiB 啟動；Render 1 CPU/1 GiB。實際 API readiness 200，合成身分 token 正常授權到測試隊伍，無效 token 401。合成 cube GLB 經 API 匯入、編輯器 frame PNG、六視角 PNG 均成功，瀏覽端未回傳原始 geometry。
- 流程完成後的 Docker stats 快照：API 89.37 MiB / 0.13% CPU、Worker 83.73 MiB / 2.06%、Render 154.7 MiB / 0.14%。這不是峰值、不是上游 AI 執行時量測。Worker 僅 idle，未呼叫真實 AI；公司 TLS/IAM、官方 SSO、兩個 AI provider 仍未驗收。獨立資源已清理。
- 補強 API 未預期錯誤統一 HTTP500/code-message-data、server request ID、限定路徑與 HTTP/business code/耗時紀錄，拒絕把原始 query、token 或 exception message 放入日誌。實際測試 1 passed，另新增維運 SQL/監控指標手冊；中央監控與正式警報尚需現場設定。

## 6. 最終加強候選版整合與實驗（2026-12-23 02:54 UTC+8）

**最終完整 gate：53 passed、0 skipped、90.05s**，實際 PostgreSQL 16 / MinIO / 最終 Linux Render 容器 `sha256:2d080c858b4fae27ccab14d8ac103ac6a0d8aac7f4253bfd9c99d62252b8d3ad`（124 Render tests pass），API 最終 Docker `sha256:fe2a01f20772bcb90e537833711b91b3c5fad623c2f5b21357617019f6e0dd0e`（273,008,420 bytes，UID/GID10001，非網路 readonly import smoke：SQLAlchemy2.0.59、Alembic `0003_legacy_cutover_guard`）。初版 44 passes 為早期基線；新測試曾發現新 private scope 不相容舊 Render、fixture 假設依賴沒有去重，修正並換新 Render image 後完整重跑通過。

- PG 18 個新 schema cases、20 個獨立歷史 PG cases：保留舊 0002 revision，九張 active table DDL 43 statements SHA 不變，新增 0003 count-only function 固定 search path、撤回 PUBLIC、app role 無 legacy SELECT 仍可安全 readiness；假造／缺報告／漂移 fail closed。沒有自動搬移或刪舊資料。
- 實際 Image2CAD 私有 HTTP synthetic producer、PG、MinIO：執行503/unknown後同 UUID精確 replay、running 持額度，delivering 釋放，七檔SHA、六張 PNG、save、pending review、同 job 新 attempt retry、跨隊權限、no browser auth forwarding 通過；無 Render 介入。實際公司 AI 尚未接入。Runbook 三個唯讀統計 SQL 已對兩個真實測試 job、三個 attempts 驗證。
- 實際重用已保存 URDF/ZIP/7z 組裝兩次：六個 instance、三個實際來源去重，parent ID 正確 remap、native joint/原始 bytes SHA 不變，原始單體 soft delete 後仍可額外組裝，原組裝覆蓋後巢狀組裝獨立重開，跨隊 open 拒絕。在瀏覽端偽造 private cacheScope 被拒絕。
- 選配 cache TLS/STS prefix-only 實際 Get/Put 成功，ListBucket、讀寫原始 key 被拒。跨 Pod same workspace 命中 1.613s，cold 7.802s，different workspace 7.825s；七 fresh Pods 故障回退均 PNG/code0/無 OOM；不啟用 shared cache 仍可用 process scoped LRU。企業 CA、IAM、lifecycle、同時 cold 競爭、流量仍需真實驗收。原有 7z archive normalization cache 仍有同 Pod 時序差異，無跨隊原始幾何端點。
- URDF 逐連桿降面獨立研究：B1 787,407→599,987；G1 430,059→399,979；合計 1,217,466→999,966 於 1 CPU/1 GiB 真實 PNG 成功，cgroup peak631.875MiB/RSS831MiB，無 OOM。所有 joint/visual matrix 誤差0；原始壓縮檔SHA不變；合成 UV/貼圖像素hash維持。研究腳本/report-only，未整合正式 scene endpoint，不提高 native exact cap、不宣稱所有 vendor 兼容（mycobot DAE 原 importer 拒絕）。
- 前端逐頁比對：16 實際 React／11 原型畫面、31 unit及正式 build、5 canonical Chrome 測試、162 語言×路由布局無結構裁切/水平溢出，18步動態示範／前後步/無原始模型下載；首頁列 geometry Δx/width=0、Δheight≤3px、Δy≤7px。修復 model/library 卡片、任務中心、六視角、編輯器、釘選重用；實際 browser 巢狀 flow 用真實契約形狀的 synthetic fixture，實際 backend 如上獨立通過。不是整站逐像素一致或官網驗收，見 frontend `docs/visual-parity/`。

**仍不能合併 main**：不將本機／合成 provider 的結果當作正式公司 SSO、Image2CAD/Text2CAD、MinIO/K8s 連線及混合負載、舊資料完整對帳、正式官網使用者驗收。完整發布門檻見 release-checklist；裁切/挖空按需求在發布之後另開分支。

- 02:58 最終 UI 補強：40-entry 本機 scene 復原/重做，原始 pin 保留，不回退服務端儲存/刪除/上傳、camera-only excluded；Ctrl/Cmd Z、Shift Z，drag/slider 同一 gesture 合併成一筆，焦點輸入無快捷鍵衝突。35/35 unit + build，實際 Chrome synthetic pointer regression（30 canonical frame requests）、native editor/nested pin regression 通過；修正組裝資源分頁追加與 native 等比 UI。


## 2026-12-23 morning follow-up

- 派工統計改用原有 partial indexes 可辨識的必要列 predicate，不掃描過期且已釋放的歷史任務；SQL 時點固定，舊未釋放 permit 和較長 source window 保留。完整本機真實 PG/MinIO/Render release suite **54 passed, 0 skipped, 94.05s** (1 existing Starlette/httpx deprecation warning)；三個測試容器均無 OOM 並移除。100,010 筆合成資料的獨立 EXPLAIN 比較，55.882ms -> 0.074ms，結果一致，非端到端 SLA。詳見 `queue-admission-performance.md`。
- 前端慢 frame 採每個 editor 一個 active request、只保留最新 pending；Chromium 實際模擬 slow response：X=1 尚未返回期間輸入 10、100，無重疊送出；完成後只送 100。38/38 unit + build、31 frame UI history/pose 測試通過。
- Render 125/125 unit，新增 native URDF metadata cache 隔離、來源變更、eviction、關節姿勢及拒絕超限回歸。原始 mesh / 關節 / exact path 不變。新 Render image 是原本已驗證 runtime 的離線 source overlay，仍須正式 registry 重建驗收。最新混合負載詳見 Render `docs/v23-mixed-vendor-capacity.md`，不要把先前全 synthetic GLB 容量當作多隊伍實際 SLA。
- main 放行條件未變更；正式 SSO/隊伍身分、兩個 AI producer POST 契約、企業 PG/MinIO/K8s 與 legacy cutover 仍需正式驗收。
