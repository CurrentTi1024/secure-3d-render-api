# 穩定物件鍵覆蓋：資料庫預約

本次只實作 PostgreSQL 預約，不掛 HTTP、不呼叫 MinIO、不改寫模型，不建立版本。
針對已儲存且未刪除的單體 GLB。呼叫端必須先驗證同隊編輯資格、目前模型摘要，
並從可信私有儲存介面取得原物件的強版 ETag（上傳器未提供）。
ETag 只當前置條件，不解讀為物件摘要。不同 SHA-256 表示內容變更，同值不進行覆蓋。

對同一資產，先取得 assets 列鎖，再讀寫 asset_write_ops。既有的局部唯一索引
保證只有一筆 prepared、writing 或 needs_reconcile。原請求只可用同一人、
相同資產、新摘要與 ETag 重送，回傳原操作現況；另一操作需等待。
已取消的預約不可重啟；可另用新操作識別值。對其他隊伍、已刪除或未儲存模型，
回資產不可用。軟刪除同樣先鎖 assets 列；有活躍覆蓋時回衝突，不會狀態競逐。

目前只允許取消本人、無 staging key、且從未開始寫入的 prepared 操作。
若寫入已開始或結果不明，禁止以逾時或例外推論失敗，不釋放保留、不允許軟刪。
尚未提供自動對帳、開始寫入或完成交易。上線前應依目標 MinIO 版本證明
同鍵 If-Match 的原子性與無條件回退不會發生，並確認讀回新舊摘要、失敗再啟動
時的 fencing、暫存影響與 PG metadata/preview 提交。不可用 HEAD 後無條件 PUT
模擬 compare-and-swap；未驗證前本工具不具備覆蓋能力。

## 同鍵條件寫入與保守復原（隔離階段）

本次開發只為已儲存且未刪除的 AI 單體 GLB、正規 workspace 下的同鍵
model.glb。保留原 DB asset ID 和 key，PostgreSQL 不建版本；既有匯入的
不可變 manifest、組裝 JSON、URDF 和資料遷移都不在此範圍。

- 受信任服務先驗證素材、雜湊、目前強 ETag，預約後後端只讓提交
  prepared → writing 的呼叫執行一次 S3 PUT。SDK 關閉自動重試，同鍵以
  If-Match 比對先前 ETag；提交前讀回確認目前 ETag 和完整 SHA-256，
  提交後再讀比對新 SHA-256，才更新 asset checksum、大小及狀態。
- writing 起使模型預覽過時，暫停私有模型取檔、參照解析及軟刪。已存在的
  組裝圖仍是儲存當時的快照；新的模型預覽及組裝預覽重新生成尚未接線。
- 逾時、取消、崩潰、412 或未知資料都不重送 PUT。寫入者崩潰由持久的
  writing 狀態保留預約；reconcile 只 GET。只有確定讀到新摘要才釋放。
  仍見舊摘要（即使 ETag 一樣）也無法證明一個先前上行請求永遠不會到達，
  所以保持 needs_reconcile、人工作業前隔離，沒有自動解鎖或回復。
- 私有 bucket 必須已實測目標 MinIO If-Match，而且服務是唯一合法覆蓋者。
  使用具明確驗證的設定初始化；演算法不依賴 MinIO 版本紀錄，也不建立新鍵。
  若部署 bucket 開啟底層版本功能，MinIO 仍可能留下物件版本；要禁止此行為，
  必須在上線前另查實際 bucket 設定。未掛正式路由，未部署，也未在此階段
  驗證目標 MinIO；另附明確 opt-in 的 loopback PG + MinIO 測試。
