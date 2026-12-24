# GLB 表面裁切 — V2.4 獨立功能分支

**預設關閉，不合併或啟用至正式環境。** 只對 Image/Video to CAD 生成、已儲存且可編輯的靜態 SINGLE GLB 提供矩形移除表面功能。Text to CAD、使用者匯入、Robot Library、URDF、組裝模型與實體布林挖空不適用。裁切為開放表面、不補洞；實體挖空另需幾何、資源及安全驗證，未有 API。

## 1. 公開 API

所有路徑為 POST /api/v1/editor/{function}，使用既有 Authorization Bearer 和可選 X-Workspace-Id，沿用 code/message/data、private no-store 與 nosniff。瀏覽器只收到受保護 PNG 與非機密數值，不回傳 GLB、MinIO URI、物件鍵、私有摘要、Worker 密鑰或令牌。會員及明確選擇 active workspace 的 Administrator 需重新確認現行權限，記錄實際 NT。

POST /api/v1/access/context 加入 data.features.surfaceCut（boolean，預設 false、須具當前 workspace 編輯權）。此為入口提示，不代表單一模型資格或授權憑證。

| 路徑（相同前綴） | Request | data（成功） |
|---|---|---|
| surface-cut-capability | assetId, expectedRevision | {enabled:false}；或 {enabled:true,boundsMinM,boundsMaxM} |
| surface-cut-preview | assetId, expectedRevision, cutterMinM, cutterMaxM, view | previewId, assetId, revision, sourceFaces, resultFaces, view, sourcePreviewPng, previewPng, expiresAt, anchorCompensationM |
| surface-cut-cancel | assetId, expectedRevision, previewId | {cancelled:true}；僅取消自身、同工作區、同修訂的未消耗預覽，冪等 |
| surface-cut-apply | assetId, expectedRevision, previewId, requestId | {id, revision}；同一 assetId 新修訂，原子替換 |

ID 為 UUID；revision 0…2^53-1、整數。AABB 三軸為原始 GLB authored coordinates（Y up，公尺，±20m），每軸至少 0.1mm；不可由螢幕座標或非權威資料推算。view 為 front/back/left/right/top/bottom 或 iso；iso 只審閱、不用作選取平面。sourcePreviewPng、previewPng 是同一相機的兩張 1000×700 base64 PNG，兩張都必須有效；每張 ≤3MiB、合計 ≤3.5MiB、私有回應 ≤5MiB。

資格以真實 generation_jobs.source_type、job_execute_log 成功狀態、assets.attempt_id 與 workspace 聯結確認：僅 image/video、已儲存、editable、single、glb、未發布引用、無額外檔案、組裝依賴及關節預設。≤1M 面的原本 GLB 尺寸校準會由既有 Render resize 烘焙成真實新幾何，scale_xyz=[1,1,1]；裁切直接使用此校準後物件的精確公尺範圍。>1M 面使用邏輯縮放，超出本功能絕對 ceiling，不接受 non-unit scale，避免錯誤距離或位移。裁切亦限零 anchor shift（誤差≤1e-8m）。絕對 wire ceiling source/result ≤1,000,000 faces、GLB 32MiB；Render 實際部署限制仍可比 ceiling 低，不由 API 或 UI 提高。歷史驗證標準 source 10k、result 100k、texture ≤4M pixels；密集模型需另外實測。

提交後重新產生七個原生 512×360 RGBA PNG（六正交+真正等角），確保 exact triangle count 非 display proxy，所有圖片、模型 bytes/sha/MIME 與寫入確認完成才原子更新。先前合法六視角模型也會升為七視角。已有儲存組裝使用獨立 immutable model pins，不受單模型替換影響。

錯誤：HTTP 200 + code 404/409/422 業務錯誤；壅塞與時間逾時為 HTTP 503；私有 Render 回應或物件校驗無效為 502。舊/取消/過期/已替換預覽、權限改變、修訂衝突、進行中 requestId 不得新寫入。已成功提交的同 actor、asset、requestId、fingerprint 原樣重送回傳原 committed revision；不同 input 相同 requestId 拒絕。網路遺失回應先查詢模型或同一 requestId，不可盲重試新 ID。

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

0008_surface_cut_intents 基於 0007_v24_role_watermark，新增一張 ephemeral 表：id、asset_id、workspace_id、actor_nt、admin_grant_id（可空、只記錄 delegated preview 時的 grant ID）、source_revision、source_sha、derived_sha、recipe、result_faces、created_at、expires_at。每 actor/workspace 一筆，PG 時鐘五分鐘到期，最後完成的預覽取代先前者。既有 asset_write_ops 是唯一 durable save ledger，不新增使用者歷史版本。Apply 比對現行 delegated grant ID；角色撤銷後重新授權不能沿用舊 previewId。

API 不跨 IO 鎖住 PG；不確定 commit-response 失敗不刪候選。Image Worker 既有 maintenance 每次刪除 ≤64 過期 intent，不碰模型物件。讀原 GLB 須 verified bucket/bytes/sha/mime；每 process 最多兩筆，與 V2.4 private HTTP slot 及 60s hard deadline 共享。Cut capability/preview/derive 和 apply-owned seven preview 都不自動重試，以 durable apply receipt 為準。

## 4. 部署及驗收

- WORKSHOP_SURFACE_EDIT 與 Render GLB_SURFACE_EDIT 預設 0，兩端 matching feature code 才能啟用。
- 使用遷移角色執行 alembic upgrade head 到 0008。新增 API role SELECT/INSERT/UPDATE/DELETE、Image worker role SELECT/DELETE 到 workshop.surface_cut_intents；其餘授權不變。此 ephemeral 表不納入歷史業務 reconciliation，legacy cutover 報告的 migrationHeads 由部署方更新。
- 降級先關閉兩端入口及 drain 所有 asset_write_ops；0008 downgrade 拒絕活躍 cut-owned asset write（其他舊 migration 防護保留），之後僅刪 ephemeral 表，已儲存模型不復原。
- 正式啟用前需真實 Fab GLB corpus、資源/故障、目標 IAM/TLS/SSO/K8s，以及 native child 安全隔離（獨立容器、無 secret 掛載、唯讀、最小 capability、network deny 等）；不把相同 UID/RLIMIT 宣稱為完整安全邊界。
- 現階段 73 cut contract cases（含 revoke/regrant、七視角嚴格 PNG、absolute ceiling、實際 loopback slow drip/no retry）通過。這不等於完整真實 E2E、密集模型或實體布林驗收；最後以實際完整測試紀錄為準。
