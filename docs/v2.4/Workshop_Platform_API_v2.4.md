# Robotic 3D Workbench V2.4 — 內部 API

**2026-12-30 平台兜底終止：** 12/30 現行 Workbench 自身終止契約（Image/Video 與 Text 共用）：正式 claim 時以 PG 時鐘固定 generationDeadlineAt，Image/Video 預設 600 秒、Text 1800 秒（PG job_runtime_config 各來源列的 generation_timeout_seconds，新 claim 取快照）；排隊、BUSY、execute HTTP 不計。delivering 不延長期限，最多為 min(原期限, delivering 時間+delivery_timeout_seconds（預設120）)。首次到 deadline 查精確 receipt，缺失／不合法到固定 deadline+reconcile_grace_seconds（預設60） 再查一次（單次讀取整體10秒；Worker 掃描、PG/儲存中斷或重啟可能造成延後）。有效終態依原流程；最終仍無有效 receipt，PG 鎖下原子 failed、釋放 Workbench 邏輯名額、清 lease/due_at、discard staging 資產、記錄 callback_receipt.platformTimeout；GENERATION_TIMEOUT（未 release）或 DELIVERY_TIMEOUT（已 release）。成功回呼後交付驗證另有快照中的 delivery_timeout_seconds（預設 120 秒）。禁止逾時終態後任何 stale callback/claim 更改結果；手動 retry 建立新 attempt 和獨立資產路徑。服務仍應在自己的硬截止停止推理及寫檔，Workbench 兜底僅撤銷平台授權，不能證明遠端物理 GPU/API call 已停止；Image 本地每 Pod 原子鎖，Text 實際 API key 容量節制依 provider。晚到匹配的終態 callback 對舊模型及七視角嘗試即時精確刪除（5 秒預算，失敗以原 file_ops 兜底），無 callback 則每日 GC 依 existing orphan grace 清理並於 receipt retention 窗口重新檢查同一組 keys；逾窗口若晚到 callback 仍可重登。receipt 依既有 retention 保存。無新增表欄位、無外部 wire 變更。

**Provider 強制邊界（需雙方實機驗收）：** 取得 claim grant 前先原子預留真實容量，容量不足回明確未受理 BUSY；只有 grant ACK 才啟動一次。自 grant 後使用單調時鐘執行 Provider 本地配置期限（預設 Image/Video 600s；Text 1800s）；目前 claim ACK 未帶截止時間，Workbench DB 值與 Provider 硬期限需雙方協調，不會自動同步。到截止立即取消可取消的計算、禁止新的推理／LLM 呼叫及後續模型或預覽寫入；無法硬中止的 GPU kernel／外部 API 呼叫仍佔用實體容量直至實際停止，繼續拒絕超量請求，不冒發 delivering／權威 failed。確認計算與寫入不再進行後，依既有 callback/receipt 發 failed（GENERATION_TIMEOUT）；若平台已終止，此回呼只按遲到回呼規則處理，不得翻轉狀態。不得自行重跑已授權的 executionId。Workbench 的邏輯 permit 與 Provider 真實容量是不同層；60 秒後僅由平台有限對帳兜底，不保證遠端硬終止，不新增 wire 欄位。

**2026-12-29 派送終止規則：** 正式生成派送（Image/Video 與 Text 分開配置）：`workbench.job_runtime_config` 按 scope：image_video 的 `max_dispatch_retries=3`、`dispatch_retry_base_seconds=30`、`dispatch_retry_max_seconds=90`；text 為 1/60/60。 僅未取得 PG claim 的 BUSY 或逾期未授權派送可重派；Image/Video Image/Video 初次加三次最多四次 execute；Text 初次加一次最多兩次 execute，退避預設 30/60/90 秒（image_video `dispatch_retry_base_seconds=30`、`dispatch_retry_max_seconds=90`，線性、無抖動，尊重較長的 retryAfterSeconds；0019 遷移生效），Worker 空閒掃描每 60 秒。逾限以 DISPATCH_RETRY_EXHAUSTED 終止、原子釋放暫佔名額、失敗 staging 資產不發布；明確不可重試的 HTTP／業務 400/401/403/404/405/413/415/422 未授權時直接 DISPATCH_REJECTED。未授權舊 claim 拒絕；已授權的任何異常不得再次 execute 或提前釋放；僅在固定截止與寬限內核對精確 receipt 或接收權威回呼，最終仍缺有效終態時平台原子撤銷邏輯授權並標失敗。手動 retry 同 Job 新 attempt，自動計數歸零。正常排隊不增加次數；沒有新增表、欄位或外部 wire 變更。

唯一現行 Workbench 契約：同名 [OpenAPI](Workshop_Platform_API_v2.4.openapi.json)。[8 AP 架構](Workbench_8AP_Architecture.md)，[10 表 135 欄完整 PG 字典](Workbench_PG_Schema.md)，[ERD](Workbench_PG_ERD.png)，[0014 遷移門檻](Workbench_PG_0014_Migration.md)。Image2CAD 影片正式生成輸入改為16組影格／mask，其他路由及 Text2CAD 契約不變；詳見現行 Image2CAD API。歷史外部文件內的 Workbench 示例以本稿為準。

- 業務 POST /api/workbench/v1/{feature}/{function}；僅私網探針 GET /health/live、/health/ready。Bearer 由官網權威驗證，X-Team-Id 為官方原始 ID，X-Expected-Team-Id 防止 scope 競態。Admin 跨隊需明確選擇；role="admin" 為管理員角色名稱；priority=0 超級管理員、1 普通管理員；無角色記錄的普通使用者 role/priority 均為 null。正式報名作品凍結，不代報名。業務錯誤 HTTP200 code/message/data，HTTP 錯誤由 transport 層處理。
- Image/Video FE 直連分割服務；按生成才上傳圖片（影片為選定16張影格）及最終選區，不上傳整段影片。Text job/text-create 支援兩互斥形態：{conversationId,requestId,name,messages,locale?} 無狀態品質檢查，奇數交替訊息且結尾 user，≤129 項、合計≤32000 字；返回 {stage:question|confirm|passed,passed,feedback:string}。{requestId,name,prompt,options?:{format:urdf|glb},locale?} 最終提交。前端保存對話，不落庫；品質檢查產品引導，不是安全授權。
- 內部執行六態 queued/dispatching/running/verifying/succeeded/failed；公開 phase 派生 uploading/upload_failed/queued/running/pending_review/saved/discarded/failed。list summary/total/items、detail 提供 executionState（可 null）、paused、updatedBy、實際可用六或七視角；無 progress/expiry。Worker 採 callback_v24，私網 X-API-Key，外部回調 wire field 不改。未授權 BUSY／超時同 attempt 最多 3 次新 dispatch，逾限 failed，已授權未知結果在截止寬限內保持 permit；最終平台 failed/release，人工 retry 同 Job 新 attempt。
- asset/delete、library/delete 為邏輯刪除：不清理已保存檔案，不移除關聯，不改 state/status；一般使用者不可直接 ID 繞過。Admin includeDeleted 可查詢、預覽、收集；Robot Library includeUnlisted、下載及刪除僅限管理員；普通使用者仍可預覽已發布模型及載入編輯器。asset/download {assetId,source,expectedRevision} 驗權、原模型／必要附件完整性、再次檢查 revision 與 manifest 後回 application/zip；若只有預覽物件遺失或無法驗證，仍匯出已驗證原件，ZIP 內 export-status.json 列出未附帶的預覽路徑，原始 manifest 不改；原件或必要依賴損壞仍失敗；不向普通使用者暴露模型原檔或 MinIO key。PNG binary 同樣按 Content-Type 解析。
- editor/frame 的 viewport 為 [width,height]，實際 CSS 畫布等比例限制至 700,000 raster pixels（每軸64..1600，省略維持1000×700）；API 原樣傳 Render，frame/pick/measure 一致重放相機和 viewport。詳見 Render 契約；私有 Render 七視角建議輸出與裁切投影維持各自契約；外部 AI 預覽不以固定尺寸驗收。
- 保存 candidate keys + revision CAS + 原子 pointer swap；僅無參照退休檔可清理。Cut preview 無 PG 草稿，簽章 receipt 綁 scope/asset/revision，apply 再次驗證；取消不需持久 API。
- Config value typed scalar，global_read_only boolean；現行可調 runtime keys 見 PG 字典 0020；config/runtime 更新 expectedUpdatedAt，runtime 只調 maxActive、workerMaxActive、admissionOpen；role/list 與 role/create 回傳 role="admin" 加 priority；role/delete expectedCreatedAt；team/set-readonly teamId+expectedUpdatedAt+expectedReadOnly。統一 createdAt/updatedAt/updatedBy。

### 七視角排序與廠商連結（2026-12-29）

所有 `availableViews` 回傳 ISO 優先：iso、front、back、left、right、top、bottom；舊六視角無 ISO，依已提交的真實 front 等圖片展示，不偽造。Provider 上傳 wire 契約及鍵名不改。

Library scope 的 asset/list 回傳 `resourceLinks: [{id,key,label,url}]`，從 common_configs 的 `robot_library_link/links` 單列 JSON 陣列讀取 active 項目，依陣列順序呈現。非 Library scope 不返回此欄位。非法連結不呈現；不允許 HTTP(S) 以外 scheme、空 host 或 URL credentials。管理員無須新增管理介面，由 DBA 管理資料列。

裁切入口預設啟用；Render 需 Linux、單 native admission 及實際有限容器記憶體至少 2GiB。合法且可編輯的保存 GLB（上傳或已成功生成，包括 Image/Video/Text）進一步由 Render 檢查；組裝、Robot Library、正式報名鎖定、額外檔案／依賴、非單位邏輯縮放不支援。此功能不是實體挖空。Render 預覽、保存 export/resize 使用一致的 GLB 相容處理；原始依賴資料仍保存，並保留安全資源上限。已驗證來源若需保留延伸材質原始資料，resize 保留原 GLB + 邏輯 scale，不因可選 exact derivative 無法輸出而阻擋保存。

NT 帳號身份、角色、隊伍成員與 Worker 管理員比對忽略大小寫。資料庫角色 PK 及 roster 小寫 CHECK 維持既有約束，SQL 正規化查詢參數並保留索引。


工作區模型名稱（生成、匯入、重新命名及組裝保存）共同使用 NFKC 正規化、去除首尾空白；以完整顯示名稱 (`SINGLE-` / `ASSEMBLY-` 為系統管理的種類前綴) 忽略大小寫與連續空白比對。禁止控制字元；系統前綴統一標準化，顯示名允許常見標點，匯出名稱另做安全轉義；衝突回 409，請改名後重試。待生成、待檢視及已保存未刪除模型同樣保留名稱；同一隊伍的併發寫入共用交易級鎖。Robot Library 另採廠商及分類的名稱範圍。

### 多照片同一物件生成（選擇性啟用）

`access/context.data.mediaLimits` 一律給 `{imageMaxBytes,videoMaxBytes,videoMaxSeconds,imageFileTypes,videoFileTypes,interactiveRetryBaseSeconds}`，DB `common_configs` group `workbench_policy` keys `image_max_mb=10` (1..20)、`video_max_mb=200` (1..200)、`video_max_seconds=180` (1..180)、`multi_image_max_count=16` (2..16)；MB 十進位 ×1,000,000 bytes，DBA 調整不須部署或新增 CRUD 界面。`features.multiImageGeneration` 僅反映工作區編輯權限；多圖為預設標準能力，無 DB 或環境變數開關。為 true 時才回 `multiImageMaxImages`（DB count）、`multiImageMaxBytes=min(imageMaxBytes×count,104857600)`。預設單張 10MB、影片 200MB／180s、16 張合計至多 100MiB（並非每張皆可達 10MB）。前端每次進入 Image/Video to CAD 先讀取 context，再渲染 accept、格式文字、大小／秒數／張數，直接採用 server 提供的有效多圖總量，沒有第二套上限或計算公式；影片在 video/upload 前須讀取本地 valid metadata，超出大小或 duration 不呼叫 Provider；Provider 驗證真實解碼安全上限；正式 job/create 重新讀取 DB；影片只驗證選定影格及最後 PTS 不超過目前秒數，原片實際總時長／大小由前端預檢及前置 Provider 解碼檢查，Workbench 不接收 MP4。Provider 無 PG，自有固定安全硬上限單張20MB、影片200MB／180秒、原件 aggregate100MiB。這是協議與解碼能力，不是前端另加的業務範圍。單照片 multipart 不變；影片採下方 16 組配對新契約。

DBA 無須重啟即可更新現行政策（`0016` seed / `0018` 約束，缺列、停用或不合法配置 fail-closed）；以 JSONB 整數設定，並保留操作者稽核，例如：

```sql
UPDATE workbench.common_configs
SET config_value = '10'::jsonb, updated_at = clock_timestamp(), updated_by = '<operator_nt>'
WHERE config_group = 'workbench_policy' AND config_key = 'image_max_mb';
-- 其他欄位同樣設定 video_max_mb=200、video_max_seconds=180、multi_image_max_count=16。
```

多照片模式使用同一 `POST /api/workbench/v1/job/create`，`sourceType=image`，multipart metadata `requestId,name,sourceType,selection` 均先於重複的 `file` 段。無頂層 mediaSha256；selection JSON 例如：

```json
{"views":[{"mediaSha256":"<64 hex>","width":1920,"height":1080,"maskBase64":"<PNG base64>"},{"mediaSha256":"<64 hex>","width":1920,"height":1080,"maskBase64":"<PNG base64>"}]}
```

重複 `file` 順序須與 views 一致，2–16 張、每張及合計依上述 DB 動態業務上限（預設 10,000,000 / 104,857,600 bytes）及總解碼像素限制（預設64 Mi pixels，保持不變），每張有互異 SHA、校正後尺寸及對應 mask。單照片不需變更。後端在完整校驗後以既有 generation input 目錄放置確定性 `source.zip` + `selection.json`，選區加入檔名，不另加表或欄位；只有成功寫入兩檔並確認後才可入隊。對外生成仍用原 requestId、dispatchId、input keys 和七視角回調。詳細資料契約見 Image2CAD API。 單圖與多圖共用每張 DB 上限；metadata 與單 Mask 2MiB 解碼限制獨立，影片最大安全上限仍為 200,000,000 bytes／180s。

正式環境默認停用直到 Image2CAD 同事確認 ZIP 能力；API 與 Worker 使用相同開關。停用後未派送多照片 ZIP（sourceType=image）保持 queued，Worker 跳過且不阻礙單張/影片；已派送但未授權的 epoch 到期可安全退回 queued，已授權的生成、回調、結果核對正常完成。再次啟用後自動續派。

### 影片 16 組正式生成輸入與來源資產（2026-12-29）
- 四個 Provider 影片路由不新增：upload 接收原 MP4/WebM 暫存、segment 純計算、propagate 成功 selected 恰16組 {frameIndex,ptsUs,maskBase64,imageBase64,imageContentType}、preview 回真正可播放 MP4。影格為原尺寸、無疊加來源 JPEG/PNG（各≤2MiB、合計32MiB；每 mask≤2MiB 合計32MiB；propagate JSON ≤96MiB）。
- 完整資料與對應預覽均取得、確認後才正式提交且不再依賴 Provider 60min 暫存；未完成顯示到期提醒，過期提示重新準備，不自動提交，不設第二個時限。未提交只持本地草稿和 Provider 暫存；離頁/切換確認清除瀏覽器資料，Provider 安全過期回收。
- `job/create` sourceType=video，multipart metadata {requestId,name,sourceType,selection} 先於恰16個 JPEG/PNG file part，無頂層 mediaSha256。selection={propagationId,width,height,frameCount,views:[{frameIndex,ptsUs,mediaSha256,maskBase64}]}。每張實際 SHA/尺寸/格式及非空二值 mask、幀/PTS 升序獨立驗證，最後 selected PTS 符合當前 DBA 秒數；不能證明原片全時長、原片真實 PTS 或模型語義來源。服務端固定順序保存 source.zip 與含 fileName 的 selection.json，Worker/回調外層不變；不發送或保存整段影片至 Workbench。影片不依賴多照片 flag；正式部署需排空舊影片任務，Provider/API/Web 同版，拒絕舊 MP4 路徑派送及 retry。
- 成功候選資產 `assets.source_material` 保存實際生成使用的 Image/Video 原圖（影片16幀）及最終配對 mask descriptor；Text 保存最終確認 prompt，不保存對話。圖片與 mask 本體在資產私有 MinIO，PG 只存有序 descriptors，既有資料表不增加。pending_review 未決定的候選持續保留可續用（不新增 TTL）；正式 Job 提交後關頁不取消，成功配對原子提交後中間 ZIP/selection 依既有每日 GC 清理，失敗可重試期間保護必要輸入。正式採納、編輯覆蓋與軟刪保留；明確廢棄依既有安全 GC 清理，未確認 mask／全時序 mask／原片／預覽均不作長期資產。一般瀏覽器不得取得原始儲存 key。舊 image descriptor 缺 mask／已清理來源不偽造資料。

## 路由清單

完整 request/response 型別位於 OpenAPI，不另造第二份 schema。

| 路徑 | 方法 | 認證 |
|---|---|---|
| `/api/workbench/v1/access/context` | POST | Bearer |
| `/api/workbench/v1/config/query` | POST | Bearer |
| `/api/workbench/v1/config/upsert` | POST | Bearer |
| `/api/workbench/v1/config/delete` | POST | Bearer |
| `/api/workbench/v1/runtime/query` | POST | Bearer |
| `/api/workbench/v1/runtime/update` | POST | Bearer |
| `/api/workbench/v1/asset/list` | POST | Bearer |
| `/api/workbench/v1/asset/detail` | POST | Bearer |
| `/api/workbench/v1/asset/preview` | POST | Bearer |
| `/api/workbench/v1/asset/import` | POST | Bearer |
| `/api/workbench/v1/asset/rename` | POST | Bearer |
| `/api/workbench/v1/asset/delete` | POST | Bearer |
| `/api/workbench/v1/library/upload` | POST | Bearer |
| `/api/workbench/v1/library/reference` | POST | Bearer |
| `/api/workbench/v1/library/visibility` | POST | Bearer |
| `/api/workbench/v1/library/update` | POST | Bearer |
| `/api/workbench/v1/library/display-prepare` | POST | Bearer（Admin） |
| `/api/workbench/v1/library/delete` | POST | Bearer |
| `/api/workbench/v1/role/list` | POST | Bearer |
| `/api/workbench/v1/role/create` | POST | Bearer |
| `/api/workbench/v1/role/delete` | POST | Bearer |
| `/api/workbench/v1/team/list` | POST | Bearer |
| `/api/workbench/v1/team/set-readonly` | POST | Bearer |
| `/health/live` | GET | 私網探針 |
| `/health/ready` | GET | 私網探針 |
| `/api/workbench/v1/job/create` | POST | Bearer |
| `/api/workbench/v1/job/list` | POST | Bearer |
| `/api/workbench/v1/job/detail` | POST | Bearer |
| `/api/workbench/v1/job/retry` | POST | Bearer |
| `/api/workbench/v1/job/delete` | POST | Bearer |
| `/api/workbench/v1/job/cancel` | POST | Bearer |
| `/api/workbench/v1/job/preview` | POST | Bearer |
| `/api/workbench/v1/job/decide` | POST | Bearer |
| `/api/workbench/v1/internal/job-callback` | POST | 私網 key |
| `/api/workbench/v1/editor/open` | POST | Bearer |
| `/api/workbench/v1/editor/frame` | POST | Bearer |
| `/api/workbench/v1/editor/save` | POST | Bearer |
| `/api/workbench/v1/editor/surface-cut-capability` | POST | Bearer |
| `/api/workbench/v1/editor/surface-cut-preview` | POST | Bearer |
| `/api/workbench/v1/editor/surface-cut-apply` | POST | Bearer |
| `/api/workbench/v1/editor/surface-cut-source` | POST | Bearer |
| `/api/workbench/v1/asset/download` | POST | Bearer |
| `/api/workbench/v1/job/text-create` | POST | Bearer |

正式外部服務、公司 SSO、網路與 K8s 資源仍須獨立驗收。

`access/context.data.mediaLimits.imageFileTypes`、`videoFileTypes` 由 migration 0021 的 `workbench_policy.image_file_types`（預設 `["image/jpeg","image/png"]`）、`video_file_types`（預設 `["video/mp4","video/webm"]`）回傳 `[{mimeType,extensions}]`。DB 維護 canonical MIME，API 提供副檔名別名；瀏覽器以內容辨識的正規 MIME 做政策檢查，不依不可信檔名。Workbench 對正式單圖／多圖原件實際解碼格式重檢，並於提交交易鎖定六列配置；影片原件由 A Provider 真實解碼，Workbench 不接收原影片，內部 16 張影格不受原照 MIME 政策限制。禁止靠配置宣稱未知 decoder 支援。Provider A 的 wire、路由與硬邊界不變。

`access/context.data.runtimeLimits` 另回 `{promptCheckTimeoutMs,editorFrameTimeoutMs,editorSaveTimeoutMs}`，由現行 DB 處理預算加傳輸裕量（90／15／150 秒）在 API 計算，前端不再寫死 390s、45s 或 240s；無效配置返回 null，對應操作明確不可用。公司 Gateway 仍需預留實際上游 transport ceiling，非業務計時值。

`access/context.data.mediaLimits.interactiveRetryBaseSeconds` 一律返回目前 DB 秒數（無效或遺失時記錄警告並回 null，互動 API 操作暫停，其他頁面不受影響）；前端每次操作固定快照，正式生成 BUSY 派發獨立於互動退避；Image/Video 30/60/90 秒與三次上限，Text 60 秒與一次上限。


### 工作台任務刪除與排隊取消（Workbench-only）

- `POST /api/workbench/v1/job/delete` JSON：`{"jobId":"<UUID>","expectedAttemptNo":1,"expectedPhase":"pending_review"}`；上傳失敗可填 0。回傳 data `{"jobId":"<UUID>","deleted":true}`。僅終態（upload_failed、failed、pending_review、saved、discarded），須隊伍寫入權限；已報名資產不可刪。成功立即自任務清單隱藏，保留 PG tombstone、request/attempt IDs 及 callback fence。重送同一刪除不復活。未保存的候選與中間檔交由現有 GC 精確 key 清理，顯式刪除不等待普通 90 日候選保留期但仍遵守 orphan grace；receipt 保持既有留存。已保存資產僅邏輯刪除，檔案及來源保留，組裝獨立 pinned 檔不受影響。
- `POST /api/workbench/v1/job/cancel` 同 JSON（attemptNo >=1，expectedPhase 必須 queued）；回傳 data `{"jobId":"<UUID>","attemptNo":1,"cancelled":true}`。只取消尚未獲得派送許可的 queued，標記 failed/QUEUE_CANCELLED、不可重試；可隨後刪除。對正在 dispatching/running/verifying 的工作不提供停止，無新增 Provider wire。競爭狀態、attempt 或 expectedPhase 不匹配回 409，已刪除原提交 requestId 不會新建任務。
- job/list、job/detail 的 `canDelete`、`canCancel` boolean 由後端依即時狀態、資產及寫入權限決定；前端顯示前述操作，正式呼叫仍在交易內重新檢查。


### Fab 共用環境元件（0026）

- `asset/list` 的 library scope 可附 `assetType: "robot" | "fab_static"`。省略時維持既有 robot 列表；第二類為環境元件。合計與分類／廠商 facet 計數按同 scope 及 assetType；非 library scope 傳 assetType 回 422。
- 管理員 `library/upload` multipart 選填同名 `assetType`（預設 robot）。Fab 元件僅 GLB，仍以既有驗證、未發布、發布、修訂、邏輯刪除管理。型別上傳後固定；DB 由管理員授權入口設定，非使用者指定。Image/Text producer 契約不變。
- library list/detail 及 editor/open 中 pinned library sources 返 `assetType`、`instanceResizeAllowed`；後者由伺服端依可信型別及 GLB 推導。原庫 `locked=true, editable=false` 不變。Fab 元件只在組裝 scene instance 以既有 dimensionsMm 調尺寸，伺服端重新核對；robot 仍禁止改尺寸。舊 pin 缺 type 時按 robot 處理；直接覆寫或裁切共用模型仍禁止。

### Fab / GLB 持久互動畫質代理與舊庫補建

原 `file_manifest.model` 始終是原檔；需要時 `extras` 增加 `role:display_glb`、`displayLod`（原始 SHA、原面數、原始座標／bounds／corners、演算法版本、proxy SHA／面數）。原件保留，不以 proxy 取代精確選取／量測／裁切／工程匯出。一般編輯 frame 僅解析來自授權且已驗證的代理；只有私網 Render 明確回報 `Display LOD rebuild required` 或 `Invalid display LOD metadata` 時一次重讀並驗證原檔、使用既有降階流程；其他錯誤不重試。組裝保存固定原檔及可用代理的獨立副本，舊 manifest 無代理時兼容原檔，合法原件不因代理不可建立而拒絕。一次性的已存 workspace GLB 補建由既有 file_ops 依原SHA與演算法版本去重，無新增表、無變更 Image/Text Provider。

`POST /api/workbench/v1/library/display-prepare` 僅 Admin，可直接準備歷史庫資產，不需原檔重新上傳。Request: `{"assetId":"UUID","expectedRevision":0,"requestId":"UUIDv4"}`；Success data: `{"assetId":"UUID","status":"ready|not_needed|unavailable"}`（實際只返回單一枚舉值）。原件版本過期409、非 Admin 403、找不到404。已存在且實際物件校驗有效的代理時返回ready，不重建；缺失／損壞記錄可在同一 CAS 替換，僅清理同一資產根目錄中的精確已退休顯示物件；未知／跨擁有者路徑不刪除。低面數或非GLB返回not_needed；安全降面或儲存不可完成返回unavailable，原檔仍可用，管理員可明確再次嘗試。既有 library/list（asset/list）和 detail 僅對 Admin 可選回傳 `displayPreparationAvailable`，無新公開檔案連結。組裝上限／私網資源預算不在此處放寬。

### 場景實例有效容量（24）

`access/context.data.editorLimits.maxSceneInstances` 是本版品質優先的 24 實例技術容量（包含重複使用相同模型的實例）。前端必須讀取有效容量；不另設 DB 欄位、前端預設或不同閾值。Workbench frame/save Scene 與私有 Render multipart 的 distinct source parts 共用 24 的上限；原有 aggregate bytes、geometry、texture、vertex 等獨立資源保護不變。超限返回 422，現有場景不修改；無持久副作用。已保存組裝依賴採每請求 verified bytes 快取，仍逐實例核對 pin、asset revision、owner，並在交付前重新校驗；不同檔案指標各自完整校驗，無跨請求快取權限。

**全屏細節預覽（2027-01-01）**：沿用 frame 接口，僅顯式 `detailPreview:true` 可用 64..1600/軸且總像素 ≤1,800,000（前端請求 1600×1120）。僅 display-only、無 selected/points/exactDisplay；私有 Render 必須 interactionProxy=true。回單張 RGBA PNG，正常編輯維持 ≤700,000，選取/量測及原檔契約不變。高畫質失敗保留 1000×700 預覽，不重試。

### 末端工具安裝（2027-01-01）

- `asset/detail`、`editor/open` 的模型與來源 metadata 增加選填 `mountPoints:[{linkId,kind}]`；kind 為 `flange`、`left_flange`、`right_flange`。由已驗證的原生 link 名稱推導，未知或歧義為空；既有 `links` 不移除，手動與歷史安裝不受影響。這是推薦位置而非機械相容性認證。
- `editor/frame` 一般選中且無 points 的回應增加選填 `selectedWorldPose:{positionMm,rotationDeg}`，世界毫米／Euler XYZ 度數。解除安裝僅採用目前場景、selected、frameSeq 一致的結果，原子清除 parentId/linkId 並使用世界位姿；子節點相對位姿不變。不可在超出既有保存範圍時截斷座標。
- 安裝在既有 scene 使用 parentId/linkId 及相對位姿；預覽不持久化，取消不改變原有裝配。無新路由、DB 表或外部 CAD 契約。
