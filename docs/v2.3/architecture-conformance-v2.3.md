# 七 AP 架構與程式一致性 Review · V2.3

日期：2026-12-23。此檔是生產放行矩陣，不將本機測試視為正式企業服務驗收。主架構圖見 [7 AP](workshop-seven-ap-architecture.md)，契約和 DDL 以同目錄最新版本為準。

## 1. 七個 AP 的實際實作

| AP / 介面 | 本次程式位置 | 核對結果 / 需要的外部條件 |
|---|---|---|
| FrontEnd | Frontend: `shared/stage-http.ts`、`features/generation/GenerateV23.tsx`、`features/editor/StageAssemblyEditor.tsx`、canonical router | Axios 統一 transport/business 提示；第一方 Bearer + workspace selector；A 直接分割不傳 token。真 Chrome / PG / MinIO / VTK 已通過；正式官網嵌入、身分取得與上游 A 實際模型聯調未完成。 |
| Backend | `v23_bootstrap.py` → `v23_app.py` → `v23_platform` / `v23_generation_routes` | 開發候選明確 factory，25 條業務 POST，無 legacy GET、X-Workshop；JSON/錯誤/Blob 契約。真 DB/物件/Render 已驗。 |
| Image2CAD Worker | `v23_generation_worker.py` / `v23_generation_input.py` / service | `image_video` scope，跨副本認領、租約/fence、回執、配額、七個物件核驗。只有確認計算結束才釋放。外部模型真回執、同 requestId 精確去重和保留期限需證明。 |
| Text2CAD Worker | 同 Worker，`text` scope，部署 provider factory | 保留不同來源配額、相同 Job 模型；無官方 adapter 時 API 明確 503，不讓工作無期限滯留。正式 upstream 契約待同事/服務方確認。 |
| Render | Render: `main.py` / `scene.py` / geometry / scheduling；API `render_client_v1.py` canonical | 私有同步 bearer，沒有 AI Job queue；實際 Linux Docker/Windows CPU VTK 驗證。4 Pod 密集場景實測找出 OOM，預設 inflight 降為 1；互動降面與高面數 assembly path 按實際品質與資源驗收。 |
| Image2CAD Service | 外部既有 AP；規格 A 六個 POST / B 兩個 POST，僅 adapter 在此 repo | 不擅自為同事模型服務寫假 production service。需真分割、VFR PTS、16 masks、實際 GLB+六視圖、錯誤/超時與 object credentials 聯合驗收。 |
| Text2CAD Service | 外部獨立 AP；由部署 adapter 配置 | 不能用 Image2CAD API 猜文字模型契約；保存 GLB/URDF+六視圖與 actual terminal receipt 均需證明。 |

## 2. 最新九表和實際讀寫對應

| Table | 寫入及讀取模組 | 已驗證的不變量 |
|---|---|---|
| `team_workspaces` | `v23_roster_sync`、`v23_platform.identity`、所有 scope-aware SQL | 官方 team ID 全域唯一、不加 event 構成鍵；單調 roster revision；之後再次驗權。正式官方同步 adapter 尚未取得。 |
| `workspace_role_grants` | `v23_roster_sync.audit_official_admin_observation` | 角色由 fresh 官方 verifier 決定；此表只記錄官方角色觀測的 grant/revoke，絕不自行賦權。 |
| `generation_jobs` | `v23_generation` service/input/routes | 同請求防重，uploading/failed/ready，無 attempt 時 attemptNo=0；原件/selection 只存 private key+摘要，輸入清理 fenced。 |
| `job_execute_log` | `v23_generation_worker` | 同 Job ID 重試新 attempt；provider UNKNOWN 不取代最後可信狀態；global/source/per-worker admission 與 release 只一次；租約過期先對帳。 |
| `job_runtime_config` | `v23_platform.metadata` / Worker claim | 三 scope 行，預設全域4、來源各2、每 worker2、新啟動2/60s；熱調整及 revision CAS。 Render 獨立不入本表。 |
| `assets` | generation decisions、platform metadata/editor/garbage | AI staging/待驗收；team import、初次組裝、existing overwrite；完整 manifest、尺寸、關節、來源依賴；soft delete 不移除現有歷史組裝的 pinned 來源。初次建立 owner/fence/lease/expiry 與有限 retired prefixes。 |
| `asset_write_ops` | platform editor/garbage | 既有資產邏輯原子覆寫、同 asset ID、完整文件組合；CAS revision；回收只處理無引用的退休 manifest，舊 owner 無法發布。 |
| `common_configs` | metadata config/query/upsert/delete | 通用 typed groups、vendor/category stable slug、停用與 revision CAS；不是 secrets storage。 |
| `robot_library_assets` | platform editor upload、metadata visibility/detail/list、garbage | 階段 staging/ready/failed，visible 僅 ready；同 request ID、fence、租約、原件+六 PNG 核驗，安全清理退休 candidate；與 team assets 隔離。 |

## 3. 架構 Review 修正及不可跳過的差異

- 歷史 `projects(id,body)` 與 phase-one public 表保留唯讀、並非新 runtime 資料來源。保留歷史 Alembic 0002，V2.3 九張業務表在獨立 `workshop` namespace；`0003_legacy_cutover_guard` 只新增固定 `SECURITY DEFINER` 數值盤點函式，撤回 PUBLIC EXECUTE，DBA 明確授權 runtime 執行而非舊表 SELECT。非空 legacy 必須由部署方交付 SHA 對應的 bounded JSON 對帳報告，CLI 驗證精確盤點，啟動/readiness 檢查凍結來源及目標基線。保留所有原資料，不自動搬移；官網唯一 team ID 映射、MinIO SHA 核對、停寫、rollback dry run 均是正式 cutover gate。
- 工作台角色權限來自可信官網。此前僅假設資料表已有隊員，現增加 `v23_roster_sync` 明確的官方 adapter 入口，不以個別 token 推斷整隊名單。部署負責人必須提供官方 verified roster 與 token verifier。
- 初次匯入、Robot Library 上傳、初次組裝：原本 MinIO 寫入前缺 durable reservation，會遺留不明孤兒。修正後以 existing nine table 內 typed owner/fence/lease/prefix/expiry，候選路徑各 fence 唯一，過期/取消/ACK lost 可恢復、GC 僅精確 prefix，ready 前不查見、不發布。對早於 V2.3 的歷史孤兒，只有 operator 安全 inventory；不盲掃刪除。
- Worker 對外慢速回應設總 deadline、reject compressed unexpected output、巨大進度及 malformed state 不得殺死進程；未確認結果不釋放、不盲目新 UUID。真 producer receipt/idempotency 仍需聯調。
- 4×1 CPU/1GiB dense 測試發現 inflight=3 在 4 RPS OOM，需 default1 + profile/測試相符；高面數策略未經實際品質、memory、P95、full-fidelity verify 不提高硬上限。使用者端必須區分近似互動和正式量測。
- 生產 Docker 預設入口為 V2.3，舊 `main:app` 不允許成為正式部署命令；正式 gateway exact route ACL 禁止外部呼叫 private render、reconstruction、health/ready。舊 UI route adapter 只映射新 POST，不允許偷偷 fallback 舊服務。
- 對外依賴特別列入 release gates：SSO/roster、兩個 producer、企業 MinIO 的 conditional PUT/version/ACL 支援、目標 K8s 四副本持續負載、舊資料遷移與安全審核。見 `implementation-verification-v2.3.md`。

- 選配跨 Pod cache：私有 Render `cacheScope` 僅由授權 backend workspace UUID 產生，瀏覽端不可傳入；本機與持久 display proxy/stat cache 按 scope 隔離，HMAC 衍生鍵不含原始路徑或 UUID 明文。獨立 MinIO bucket、TLS、受限前綴權限、過期及 cold fallback；預設關閉。實際本機 TLS+STS 七 Pod 場景和跨隊伍相同來源不命中通過。URDF 7z 原有 archive cache 的同 Pod 時序差異仍記錄，非原始 geometry 外洩。
- API 新增安全錯誤 envelope、request ID 及限定路徑的耗時/HTTP/business code 日誌，Worker queue SQL 於獨立 PG 執行驗證；請在公司現有監控中接上 dashboard 和警報，不額外增加第八個 AP。
