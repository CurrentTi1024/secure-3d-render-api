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

本次尚未從 Render 取得組裝的六視角。已儲存組裝的 preview_status
維持 absent，不產生或回傳假的預覽。只驗證新建，不實作已儲存組裝覆蓋；
仍無正式 HTTP 路由、實際 UI 和 Render 接線。
