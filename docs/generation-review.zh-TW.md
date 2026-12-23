# AI 結果決策：資料層

僅用於已取得隊伍權限、此隊當前 attempt 已交付、AI 結果可供確認時。
API 呼叫者必須先解析可信身分以及隊伍權限，不可直接轉送使用者提供的
workspace UUID。正式應用未掛載 HTTP 路由。

- 同一資產列鎖內，將待確認結果一次轉為儲存或廢棄；任務仍是已交付。
- 相同動作及相同尺度可重送，第二次不寫入；另一決策或不同尺度回衝突。
  以同隊、任務、預期 attempt、動作和尺度作為固定決策的語義冪等鍵，
  不另建請求表。後續如支援對已儲存資產再改尺度，不能把此重送當校正 API。
- 模型檔及六視角原始結果都保持原樣，不呼叫 Render，不改 MinIO 物件，
  不增加版本。只在 PostgreSQL 儲存 GLB 的 XYZ 相對比例；非等比會把
  已儲存模型的預覽標示過時，不用舊畫面冒充校正後的結果。
  URDF 比例校正不在此階段開放。未接 UI，不處理絕對尺寸或單位換算。
- 單純廢棄不設軟刪時間；兩者是不同生命週期。錯隊伍或非當前已交付
  attempt 均回結果不可用。

## 隔離 HTTP 路由

用 generation_editor_scope 與可信的 VerifiedEditor 提供者明確掛載 `generation_review_router`，不是正式設定。
`POST /api/generation/v1/decision?teamId=...`，不帶隊伍時用自己的預設隊伍；
帶隊伍也只能寫入確認具有編輯資格的預設隊伍。此早期規則已由 V2.3 明確 Admin 跨隊讀寫且禁止代報的使用者要求取代；舊路由不掛載正式服務。傳入 `jobId`、`expectedAttempt`、`action`
（`save` 或 `discard`），可選 `scaleXYZ` 三個正數。成功回傳
`data.assetId / assetState / scaleXYZ`。沿用 code/message/data 格式，
除未驗證身分為 HTTP 401 外，業務拒絕在 HTTP 200 回非零 code。

六視角的私有讀取仍未掛載：正式 UI 需等驗證權限的圖片讀取與實際觀看流程備妥，
才能開放決策操作。本路由不提供 MinIO 物件鍵、不生成公開網址，也不呼叫 Render。
