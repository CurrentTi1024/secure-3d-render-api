# 六視角預覽：私有二進位 API（待串接）

`POST /api/generation/v1/preview?teamId=...`，請求 JSON `{ "assetId": "<uuid>", "view": "front" }`。`view` 僅接受 front、back、left、right、top、bottom。成功為 HTTP 200 PNG/JPEG bytes，不包 JSON；前端採 Axios binary response、離頁釋放 object URL。錯誤由正式 API 共用 HTTP error handler 處理，不回傳 MinIO 地址、檔名、憑證或 exception 原文。圖片回應禁共用／長久快取，傳回正確 Content-Type 並禁止 MIME 嗅探。

路由不預設掛載。部署時共用任務查詢的已驗證 workspace dependency；省略 teamId 取登入者隊伍，顯式跨隊依官方授權。資料庫以 workspace 與 asset ID 同時過濾；只顯示 pending_review 或 saved、未刪除且 preview ready 的資產。只讀該視角的 canonical key；驗證濾除舊格式／跨工作區 key，固定私有 bucket。取檔後重新檢查記錄，避免取檔期間廢棄或更換引用時送出舊圖。

API 應使用獨立的 read-only S3 憑證，只允許指定 bucket 的 canonical previews 路徑。注入基於固定 origin、TLS 和有界 timeout 的 boto3 client（`.[atomic-storage]` 依賴），應用 lifespan 結束時 await reader.aclose()。每圖最多 4 MiB／4096 px 最長邊／1200 萬像素。拒絕格式矛盾、半截／多幀圖像、非預期編碼；S3 thread timeout 不提前釋放仍在執行的 slot。此路由不讀原始模型、不簽名發 URL、不呼叫 Render。正式網站身分和 live MinIO 權限仍需驗收。
