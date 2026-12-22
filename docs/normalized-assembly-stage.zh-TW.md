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

尚未開放 HTTP、MinIO 寫入、發佈或組裝覆蓋。允許原子條件儲存 assembly.json 之前，
需實測指定儲存端對同鍵的 create-or-same，再在最終交易中重驗參照與預約資料並公開。
預約階段不是檔案已存在或可見的證據，也不是原場景與實際 Render／瀏覽器行為驗收。
