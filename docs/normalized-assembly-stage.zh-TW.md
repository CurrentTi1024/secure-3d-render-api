# 組裝引用：隔離實作與放行界線

穩定引用組裝由 workspace_id 隔離，manifest 用 schemaVersion 1、instances，
每個 instance 指定 id、assetId、source（workspace 或 library）及位移、旋轉、
比例，可附 parentId/linkId、關節值。拒絕舊版 assetVersion，不自動遷移。
正規 JSON 為確定性位元組、SHA-256；以 ASSEMBLY- 為顯示名稱前綴。

- 新組裝限同隊已儲存未刪除單體，或已發佈的共用庫。禁止嵌套組裝，來源不能混用。
- 真實舊組裝只有在同隊已儲存列、私有位置、大小與內容摘要匹配後才可載入。
  其已有釘選可指向仍保留的軟刪除單體或已下架庫模型；草稿從不成為可讀來源。
  這不是把舊版本改用當前檔案的遷移工具。
- 限 24 個實例、512 KiB manifest、合計唯一來源 64 MiB。拒絕跨隊、重複實例、
  循環、遺失父節點、不成對的 parent/link、非有限或超界數值。
- 關節／附著只接受後端可信且和目前來源摘要匹配的原生 metadata；目前不從
  Render 動態取 metadata。關節值沿用原生單位（轉動弧度、線性公尺）；界限由 metadata 定義，不從瀏覽器取得。
- 預約鎖定參照資料，將同一 ASSEMBLY id 與工作區、所有人、JSON 摘要及標準私有物件鍵
  綁入不可見的 staging；相同內容可安全重送，不同內容不覆寫。

預約階段本身不是檔案已存在或可見的證據，也不是原場景與實際 Render／瀏覽器行為驗收。

## 新建組裝的私有條件寫入

儲存呼叫端可注入明確的私有 S3 儲存器。只接受同一固定 bucket、
robotic_workshop/workspaces/{workspace UUID}/assets/{asset UUID}/assembly.json、
application/json 且上限 512 KiB。第一次 PUT 必須 If-None-Match: *，
收到成功後也要讀回核對類型、長度與完整 SHA-256。既有同鍵只准內容完全相同，
不走無條件 PUT，也不刪除衝突物件。確認後重新開啟 PG 交易，
鎖住並再驗每個來源，最後才將精確的 staging 記錄轉成 saved。
若上傳完成但來源已在期間移除或下架，保留不可見 staging 和物件供對帳；
不得因不明結果回收或用另一份內容覆蓋。

只實作新建，不實作已儲存組裝覆蓋；仍無正式 HTTP 路由和實際 UI 接線。

## 新建組裝的六視角（隔離測試）

有注入 preview renderer 時，儲存改為嚴格模式：用資料庫已驗證的來源識別值、
格式、長度、雜湊、尺度產生 Render 計畫。來源讀取介面只可依工作區、來源種類及
資產 UUID 解析私有檔，並在讀取時限長度；Render 發送前再核對實收長度及雜湊。
組裝節點保留公厘位移、度數旋轉、原生關節值和附著關係。單體已存尺度與實例尺度相乘。
以既有私有 POST preview-six 拿到固定 512×360 的前後左右上下 PNG，
逐張驗證格式、位元數、像素和實際解碼。背景執行槽不因呼叫者中斷而提早釋放。

assembly.json 保持不變。另將組裝摘要、來源指紋、六圖的大小與摘要寫入
assembly-preview-manifest.json；用同樣的條件建立和回讀確認，再寫
assembly-previews/{view}.png。只有完整同一組圖和目前來源指紋都確認，
才在 PG 原子更新 ready 及六鍵。部分失敗保持不可見 staging；同一組 bytes 可重送。
重新渲染若位元不同會與既有預覽 manifest 衝突並安全停止，不可混存；
後續接上私有預覽讀取與對帳後，才能直接重用已驗證暫存圖而不重渲染。
未注入 renderer 的資料層呼叫仍只能儲存為 absent；正式 UI 儲存必須注入真正 renderer。
此為儲存當時的預覽；後續變更模型尺度或幾何需另接預覽失效／重新產生流程。

目前源檔 reader 為可信注入介面，資料層無正式 HTTP／官網身份與私有 reader 接線。
已用本機測試服務實際 POST VTK（EGL）混合 GLB 與有關節的 URDF，
驗證真實六張效應與 staging/ready 閘門；儲存測試替身不代表目標 MinIO 的實測。

### 私有來源 adapter

ScopedAssemblySources 要求注入可信的 workspace 授權查核並綁定同一 workspace，
每次讀取前後重查授權及 DB 資產條件。新組裝只讀仍已發佈的 Robot Library 和同隊
未軟刪除的已儲存單體。固定 bucket/key 格式、長度、原始內容類型和 SHA-256
均驗證，絕不回傳模型給瀏覽器。隊伍目前接受正規 model.glb 或生成的原始
robot.zip；尚無正規隊伍匯入對外路由。共用庫直接讀原始 URDF／ZIP／7z，
不以 render.glb 取代關節來源。庫 rig metadata 驗證私有 manifest 所定摘要，
隊伍 rig metadata 必須經已注入的內部 Render rig 操作求得；兩者均和原始素材
SHA-256 綁定。現階段仍不掛正式 HTTP，此早期路由未掛載正式 HTTP；V2.3 的經官網驗證 Admin 顯式跨隊編輯政策另見 workshop-platform-api-v2.3.md，禁止代報。

### 私有匯入與隔離 HTTP

隊伍匯入的 GLB／URDF／ZIP／7z 可依 import/ 底下的固定檔名及 manifest 讀取，
原始檔及 rig metadata 均核對摘要。使用者標記為組裝的匯入是單一不透明的幾何參照，
不展開也不允許當作任意可遞迴的組裝 JSON。平台自己儲存的 assembly_json 組裝
不可被巢狀加入；沒有舊版引用扁平遷移。

明確掛載 assembly_editor_router 才會出現 POST /api/assemblies/v1/preview、/frame、
/save。請求共同欄位 manifest（schemaVersion、instances）。Frame 可傳 view、
selected、points、frameSeq 及相機參數，回傳畫面或量測結果，不回傳模型檔與私有
物件路徑。Save 傳 requestId（UUIDv4）及 modelName，只新建，不實作覆蓋，
也不允許缺圖的 fallback。路由需要可信 team editor scope，加上能再次驗證
workspace 權限的每請求來源工廠。這些路由未掛到正式 app，還沒有正式官網權限轉接。

POST /api/assemblies/v1/source 為同一個未正式掛載的編輯器路由，請求 source
（workspace／library）和 assetId。只回 dimensions_mm、links、controls 及資產識別。
已存尺度反映在尺寸；關節維持原生單位。庫或匯入模型使用經摘要驗證的 metadata，
沒有現成 metadata 的生成結果，只在使用者進入編輯器提出請求後使用私有 Render
inspect（原生模型先轉換並取 rig），不是 AI Worker 的任何階段。跨隊、未發佈、
已刪除或授權撤離不得讀取。絕不回傳原始檔、儲存位置或下載網址。

組裝結果相簿可選擇掛載 POST /api/assemblies/v1/saved-preview（assetId、view）。
僅回傳同隊已儲存且未軟刪除的原生組裝 PNG。讀取前後驗證資料列和六向標準鍵，
以預覽 manifest 核對原組裝摘要、視角的圖片長度、格式、摘要及尺寸，不呼叫 Render，
也不讀模型檔。匯入的組裝模型依原匯入相簿端點檢視。該路由未預設掛載。

### 點選 instance／link（staging）

`POST /api/assemblies/v1/pick` 使用與 frame 相同的隊伍授權及場景來源。
請求包含 `manifest, view, span, center, azimuth, elevation, frameSeq, point:[x,y]`；
`point` 是實際 PNG 可見矩形中的 [0,1] 座標，不含外圍留白。
回傳 `{frameSeq, hit: null | {instanceId, linkId}}`；過時序號由前端丟棄。
只有 VTK 明確回報 NoSurface 時才是 miss；其他 validation、權限及
Render 錯誤仍是錯誤。此路徑不改場景、不回傳 PNG 或幾何資料。
目前重用私有 frame 的單點 CellPicker，內部仍會產生圖層；不可把這個
版本當成「免算圖」的低延遲拾取，前端只在點擊時請求。

### 重新開啟已儲存組裝

明確掛載 POST /api/assemblies/v1/open，請求 assetId。回傳 data.assetId 和
data.manifest（原始 schemaVersion、instances、穩定引用、轉換、附著、關節）。
限本人隊伍的可信編輯者，目標必須為已儲存、未刪除的原生 assembly_json。
後端核對 PG 摘要、長度、標準物件位置、原始 JSON 位元組與權限，驗證完成前
不查詢其引用內容；只會回傳 JSON 描述，不回 bucket、key、模型或下載網址。
已保存的組裝仍然可開啟既有下架／軟刪引用；有關節或附著時使用對應的可信 rig
資料。新選取、編輯 frame 和新建儲存仍拒絕此類引用；本階段不承諾含下架模型
的舊組裝可再編輯或覆蓋。

### 現有組裝覆蓋：設計門檻，未實作

同鍵組裝牽涉 assembly.json、六個 PNG、預覽 manifest 共八個物件。
MinIO 的 If-Match 只保證單一鍵，不提供多物件交易。不能用八次 PUT
當成原子操作，也不能讓瀏覽器在中間讀出模型新、圖片舊的組合。

1. 先按授權鎖住 asset 與唯一 asset_write_ops；精確核對目前 manifest 摘要、
   所有舊物件 ETag 與 SHA。真實 Render 產生完整新六圖，記錄來源指紋。
   用受限短期控制物件保存新舊摘要、每鍵的 ETag 與暫存物件位置，綁定 operation id，
   不建可見模型版本。進入 writing 後，所有 open、gallery、metadata、delete
   與編輯讀取都不得讀這筆組裝，包括併發讀取須二次驗證。
2. 單一持久 fencing 狀態下才允許依每鍵舊 ETag 做條件覆蓋；寫回描述 manifest
   在最後。每鍵讀回大小與 SHA；替換內容之外不產生常駐資產鍵。
   單鍵已變更即有部分提交風險，任何逾時或不明結果不得盲重送。
3. GET-only 復原只有在八鍵全都吻合預定新內容、來源指紋仍可用且沒有未完成的
   舊寫入時才可完成。全舊、混合或未知都維持隔離，需先證明原寫入者停止，再
   由明確人工流程決定是否依當前 ETag 推進，不自動解鎖、不用無條件 PUT。
4. 完整內容驗證後，在 PG 同一交易更新 checksum、大小、六視角鍵、ready 與 done；
   這才是讀取恢復的唯一點。控制物件不是歷史版本，只有確認操作結束才可回收。
   必須先在目標 bucket 驗證 CAS、版本設定、部份失敗及跨程序復原，否則不啟用覆蓋。

### 已裝接物件的拖曳座標

沿用受保護 `/frame`：選中附著 instance 時，搭配同一幀的
`selected`、`frameSeq` 回傳經驗證的一對三維 `localRight` /
`localUp` 單位向量。兩向量均在父 link 的局部座標；原生 Render 已用
`mount = parent_world @ link_pose`，再以 `mount[:3,:3].T` 變換
鏡頭的 right/up。URDF scale 已處理 link 位移與視覺幾何，沒有額外
縮放旋轉矩陣。整個 child local pose 的位移仍以 mm 表達。

`local_delta_mm = span_mm / displayed_image_height * (dx * localRight - dy * localUp)`。
前端只使用所選 instance 且序號一致的幀。附著物件沒有有效局部向量時
不允許退回世界軸，避免拖到錯誤方向。未附著物件仍使用世界 right/up。
路徑不回傳模型，也沒有新增公開 endpoint。
