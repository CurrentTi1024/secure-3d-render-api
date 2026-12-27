# GLB 表面裁切 — V2.4 獨立功能分支

**預設關閉，不合併或啟用至正式環境。** 只對 Image/Video to CAD 生成、已儲存且可編輯的靜態 SINGLE GLB 提供矩形移除表面功能。Text to CAD、使用者匯入、Robot Library、URDF、組裝模型與實體布林挖空不適用。裁切為開放表面、不補洞；實體挖空另需幾何、資源及安全驗證，未有 API。

## 1. 公開 API

所有路徑為 POST /api/workbench/v1/editor/{function}，使用既有 Authorization Bearer 和可選 X-Workspace-Id，沿用 code/message/data、private no-store 與 nosniff。瀏覽器只收到受保護 PNG 與非機密數值，不回傳 GLB、MinIO URI、物件鍵、私有摘要、Worker 密鑰或令牌。會員及明確選擇 active workspace 的 Administrator 需重新確認現行權限，記錄實際 NT。

POST /api/workbench/v1/access/context 加入 data.features.surfaceCut（boolean，預設 false、須具當前 workspace 編輯權）。此為入口提示，不代表單一模型資格或授權憑證。

| 路徑（相同前綴） | Request | data（成功） |
|---|---|---|
| surface-cut-capability | assetId, expectedRevision | {enabled:false}（包括無目前 canEdit 權限）；或 {enabled:true,boundsMinM,boundsMaxM} |
| surface-cut-source（新） | assetId, expectedRevision, view（六向正交） | assetId, revision, view, projectionId, width, height, spanM, centerM, right, up, depthMaxMm, imagePng, boundsMinM, boundsMaxM |
| surface-cut-preview（V2） | assetId, expectedRevision, selectionView, projectionId, selection, depthMm, through, view | previewId, assetId, revision, sourceFaces, resultFaces, view, sourcePreviewPng, previewPng, expiresAt, anchorCompensationM |
| surface-cut-preview（既有 V1） | assetId, expectedRevision, cutterMinM, cutterMaxM, view | previewId, assetId, revision, sourceFaces, resultFaces, view, sourcePreviewPng, previewPng, expiresAt, anchorCompensationM |
| surface-cut-cancel | assetId, expectedRevision, previewId | {cancelled:true}；僅取消自身、同工作區、同修訂的未消耗預覽，冪等 |
| surface-cut-apply | assetId, expectedRevision, previewId, requestId | {id, revision}；同一 assetId 新修訂，原子替換 |

ID 為 UUID；revision 0…2^53-1、整數。AABB 三軸為原始 GLB authored coordinates（Y up，公尺，±20m），每軸至少 0.1mm；不可由螢幕座標或非權威資料推算。view 為 front/back/left/right/top/bottom 或 iso；iso 只審閱、不用作選取平面。sourcePreviewPng、previewPng 是同一相機的兩張 1000×700 base64 PNG，兩張都必須有效；每張 ≤3MiB、合計 ≤3.5MiB、私有回應 ≤5MiB。

資格以真實 generation_jobs.source_type、job_execute_log 成功狀態、assets.attempt_id 與 workspace 聯結確認：僅 image/video、已儲存、editable、single、glb、未發布引用、無額外檔案、組裝依賴及關節預設。≤1M 面的原本 GLB 尺寸校準會由既有 Render resize 烘焙成真實新幾何，scale_xyz=[1,1,1]；裁切直接使用此校準後物件的精確公尺範圍。>1M 面使用邏輯縮放，超出本功能絕對 ceiling，不接受 non-unit scale，避免錯誤距離或位移。裁切亦限零 anchor shift（誤差≤1e-8m）。絕對 wire ceiling source/result ≤1,000,000 faces、GLB 32MiB；Render 實際部署限制仍可比 ceiling 低，不由 API 或 UI 提高。歷史驗證標準 source 10k、result 100k；本次 Render 經真實 Linux 私有 HTTP 測試到 source/result 1M、texture ≤4M pixels。僅在有限 cgroup ≥2GiB、單 native admission、顯式啟用與其他安全門檻均滿足時可使用該 ceiling；實際 Fab corpus 與持續並發仍須另測。

提交後重新產生七個原生 512×360 RGBA PNG（六正交+真正等角），確保 exact triangle count 非 display proxy，所有圖片、模型 bytes/sha/MIME 與寫入確認完成才原子更新。先前合法六視角模型也會升為七視角。已有儲存組裝使用獨立 immutable model pins，不受單模型替換影響。

錯誤：HTTP 200 + code 404/409/422 業務錯誤；壅塞與時間逾時為 HTTP 503；私有 Render 回應或物件校驗無效為 502。舊/取消/過期/已替換預覽、權限改變、修訂衝突、進行中 requestId 不得新寫入。已成功提交的同 actor、asset、requestId、fingerprint 原樣重送回傳原 committed revision；不同 input 相同 requestId 拒絕。網路遺失回應先查詢模型或同一 requestId，不可盲重試新 ID。

### V2 影像選取協定（獨立功能分支）

- source 僅讀取，不建立 intent、不修改 asset、不提供 GLB 或 object storage 位置；需可編輯 workspace、同一資產 revision、可驗證的原始模型 SHA，且 Render 完成後重新驗證官網權限與 revision/SHA，才回傳 PNG。圖像長寬固定 1000×700，PNG base64 原始大小上限 3 MiB；與 preview 同樣嚴格檢查 PNG framing、CRC、色彩格式及禁止隱藏 metadata/trailing bytes。
- view／selectionView 從 front/back/left/right/top/bottom 擇一；view 在預覽 request 則為 review angle，可另選 iso。source 傳回正交 authored frame：spanM 垂直跨度為 max(1.12 × bounding-box diagonal, 0.01 m)，centerM 是原始模型座標框中心，right/up 是正交單位向量，depthMaxMm 是該視向模型厚度（0.1~40000 mm）。projectionId 為 Render 對既定 source digest、演算法、相機參數與視向產生的 64 位小寫 hex SHA256；preview/derive 必須由 Render 重算確認。前端永不傳入相機矩陣或改寫 frame。
- selection 為帶 shape 的 union：rectangle／ellipse 接受 bbox: [left, top, right, bottom]（四值均在 0~1，左<右、上<下）；polygon 接受 points: [[u,v], ...]，3~64 個有序、互異且不重複閉合點的頂點。拒絕自相交、退化輪廓、額外欄位、非有限值、數字字串及 boolean 數字替代；API 預先驗證基本輪廓，Render 再依物理尺度、容差、面數、拓撲與工作量判斷。V2 前端用真實正交 PNG 作指標映射，不能用 bbox 示意代替真實影像；圓形是橢圓工具的等物理半徑模式。
- depthMm 是從近端模型平面朝視線內部的裁切深度，至少 0.1 mm、至多來源 depthMaxMm；through 必填 boolean，true 時 depthMm 必須等於 source depthMaxMm（Render 1e-6 mm 容差）。裁切為移除 prism 內表面，不是挖空實體或產生封閉新孔壁。
- API 將 algorithm=surface-prism-v2、sourceSha256 與完整選取 recipe（selectionView、projectionId、selection、depthMm、through）保存在現有 intent JSONB，保留不變的 expiresAt、previewId、workspace、actor、grant、source/derived SHA 與 CAS 規範；review view 不屬於幾何 recipe。apply 重驗完整 recipe schema、來源 hash、版本、權限、預覽與衍生檔摘要，不需要新的資料表，也不重用客戶端提供的影像或矩陣。private Render transport 針對 surface-cut-source 的 PNG JSON 和 V2 preview 使用現有 hard deadline/no retry 與 5 MiB response limit，derive 仍為 private binary；API 對來源 frame 和 preview echo 嚴格校驗，錯誤 upstream payload 為 HTTP 502。
- Private Render V2 wire：surface-cut-source request 僅 algorithm、sourceSha256、view；成功 data 回傳 algorithm、sourceSha256、sourceFaces、view、projectionId、boundsMinM、boundsMaxM、width、height、spanM、centerM、right、up、depthMaxMm、imagePng。surface-cut-preview request 為 algorithm、sourceSha256、selectionView、projectionId、selection、depthMm、through、view；data 精確 echo 全部 request fields，另 sourceFaces、resultFaces、derivedSha256、anchorCompensationM、sourcePreviewPng、previewPng。surface-cut-derive request 去除 review view，加入 expectedDerivedSha256，成功為原始 private GLB binary + source/derived SHA headers。Render 以原始 GLB bytes 重算 canonical projection，projectionId 不符或深度／選取無效由 Render 拒絕（code 422），不得寫入 intent 或資產。
- 舊 surface-window-v1 AABB request 及短期持久化 recipe 相容保留；V2 不接受混用 V1 cutterMinM/cutterMaxM 與新 selection 欄位。現有 capability V1 API 仍可探測資格，新 FE 採 V2 source/preview。候選分支預設關閉；部署時需成套配對 API、Render、FE 版本，不對 main 或既有網站自動啟用。


## 2. 技術鏈路

~~~mermaid
sequenceDiagram
 participant B as 瀏覽器（僅 PNG）
 participant A as Backend API（團隊授權）
 participant P as PostgreSQL
 participant S as 私有 MinIO
 participant R as Render Service
 B->>A: 模型資格與預覽
 A->>P: 確認 image/video 來源及修訂
 A->>S: 讀取並驗證原模型
 A->>R: 傳送私有 GLB、SHA、裁切區
 R-->>A: 同相機 PNG pair、私有 derivative SHA
 A->>P: 再查權限及版本，建立五分鐘 intent
 A-->>B: PNG pair 與 opaque previewId
 B->>A: 明確確認（previewId + requestId）
 A->>P: 鎖定資產，檢查來源／權限／intent，消耗並建立 write ledger
 A->>S: 再讀相同來源，驗證摘要
 A->>R: 原 recipe + expected digest 重新產生
 R-->>A: 私有 GLB binary，絕不傳瀏覽器
 A->>R: 真實七視角與 exact metadata
 A->>S: 候選檔全部寫入校驗
 A->>P: 再授權、來源 revision/hash CAS、lease fence
 Note over P: 同資產指標、修訂與 durable receipt 同交易更新
 A-->>B: 新 revision（無 GLB）
 Note over S,P: 既有 GC 僅處理不可達舊 candidate，不影響組裝 pins
~~~

## 3. PG migration 與隔離

0008_surface_cut_intents 基於 0007_v24_role_watermark，新增一張 ephemeral 表：id、asset_id、workspace_id、actor_nt、admin_role_create_time（可空、只記錄 delegated preview 時的 grant ID）、source_revision、source_sha、derived_sha、recipe、result_faces、created_at、expires_at。每 actor/workspace 一筆，PG 時鐘五分鐘到期，最後完成的預覽取代先前者。既有 asset_write_ops 是唯一 durable save ledger，不新增使用者歷史版本。Apply 比對現行 delegated grant ID；角色撤銷後重新授權不能沿用舊 previewId。

API 不跨 IO 鎖住 PG；不確定 commit-response 失敗不刪候選。Image Worker 既有 maintenance 每次刪除 ≤64 過期 intent，不碰模型物件。讀原 GLB 須 verified bucket/bytes/sha/mime；每 process 最多兩筆，與 V2.4 private HTTP slot 及 60s hard deadline 共享。Cut capability/preview/derive 和 apply-owned seven preview 都不自動重試，以 durable apply receipt 為準。

## 4. 部署及驗收

- WORKSHOP_SURFACE_EDIT 與 Render GLB_SURFACE_EDIT 預設 0，兩端 matching feature code 才能啟用。
- 使用遷移角色執行 alembic upgrade head 到 0012。新增 API role SELECT/INSERT/UPDATE/DELETE、Image worker role SELECT/DELETE 到 workbench.surface_cut_intents；其餘授權不變。此 ephemeral 表不納入歷史業務 reconciliation，legacy cutover 報告的 migrationHeads 由部署方更新。
- 降級先關閉兩端入口及 drain 所有 asset_write_ops；0008 downgrade 拒絕活躍 cut-owned asset write（其他舊 migration 防護保留），之後僅刪 ephemeral 表，已儲存模型不復原。
- 正式啟用前需真實 Fab GLB corpus、資源/故障、目標 IAM/TLS/SSO/K8s，以及 native child 安全隔離（獨立容器、無 secret 掛載、唯讀、最小 capability、network deny 等）；不把相同 UID/RLIMIT 宣稱為完整安全邊界。
- 既有單元與真實跨模組驗證見最終實測紀錄。

### PG 增量 ERD（既有九張 domain 表不變）

~~~mermaid
erDiagram
 TEAM_WORKSPACES ||--o{ ASSETS : 擁有
 TEAM_WORKSPACES ||--o{ SURFACE_CUT_INTENTS : 限定工作區
 ASSETS ||--o{ SURFACE_CUT_INTENTS : 綁定來源修訂
 ASSETS ||--o{ ASSET_WRITE_OPS : 原子儲存紀錄
 SURFACE_CUT_INTENTS {
   uuid id PK
   uuid workspace_id FK
   uuid asset_id FK
   text actor_nt
   timestamptz admin_role_create_time
   bigint source_revision
   text source_sha
   text derived_sha
   jsonb recipe
   int result_faces
   timestamptz created_at
   timestamptz expires_at
 }
~~~

## 5. 最終獨立分支實測（2026-12-24）

| 門檻 | 實測結果 |
|---|---|
| 完整 inherited V2.4 + cut release verifier | 259/259 通過，154.10 秒，JUnit 0 failure / error / skip。 |
| 實際環境 | API runtime 6f618d76b0c7b2b978f236c440d4e0b0a0b108b6；Render fa6e616187effcacee8746c3da2709658aea3df1；PG16、MinIO、Linux VTK，Render 1CPU/2GiB，pinned 既有 dependency image d9e941cbac90，實際編譯後前端。 |
| 真實 browser | 已採用實際合成 Image→CAD job 生成、儲存及 nonuniform 240×150×96mm 校準之 GLB；Chromium 29 POST、12→20 triangles、同 asset revision 1→2、同相機前後 PNG 各16,811 bytes 且不同、七張512×360原生 PNG。零 browser error / download。官網與 AI producer 為測試替身。 |
| 真實資料庫及 MinIO | 來源 image job 成功、upload/text/assembly 皆拒絕；校準後 scale=[1,1,1] 與 authored 實測尺寸一致，兩軸非等比；preview cancel/superseded/expire、PG TTL GC、跨 actor、Administrator 撤銷後 grant 改變防護、precommit 503 fence、concurrent exact request apply 一次、相同 request 重播、獨立 assembly pins 皆驗證。 |
| 失敗修正 | 初次全套 257 pass/1 fail：0008 的跨功能 downgrade guard 過廣，先於原有 ISO 0005 active-operation guard 觸發。改為由現行 cut durable staging_map marker 識別本功能，保留既有 ISO 防護；真實 PG 兩獨立 guard focused 2/2，7.38 秒，再完整重跑。未放寬實際資產安全。 |
| 容器清理 | 三容器 OOM=false，Render full QA cgroup memory.peak 655,417,344 bytes（非 dense benchmark）；各自驗證 exact IDs/label 並清理，無臨時憑證留檔。 |
| 獨立 Render 密集研究 | Render fa6e616 真實 HTTP1CPU/2GiB of 1M textured cylinder/plane、999,698 synthetic machine 提供實證。1M faces / 4M texture plane preview 4.52s、derive 2.64s、memory.peak 1,168,916,480 bytes；1GiB gate 禁用。完整數據位於 Render 主分支的 docs/verification/surface-cut-dense-results-20261224.json。API 端到端密集模型仍未測，不能宣稱正式 Fab 支援。 |
| 實體挖空 | 僅 Render 獨立 Manifold 幾何研究、無 production route。此功能預設關閉。 |

獨立分支本機 release gate 已完成。正式公司 SSO、真實 Image/Video→CAD 生成服務、權限/IAM/TLS、目標 K8s 與 Fab corpus/長時間負載，以及正式安全隔離仍須部署方驗收，不能以 synthetic E2E 代替。

私網 Render POST /api/render/v1/{surface-cut-capability,surface-cut-source,surface-cut-preview,surface-cut-derive}；沿用私網 X-API-Key，不經公開 OAuth2 upstream。
