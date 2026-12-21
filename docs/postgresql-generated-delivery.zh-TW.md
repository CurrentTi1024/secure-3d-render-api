# 第 2 階段（部分）：生成模型驗檔與封存契約

此段提供可離線呼叫的 `prepare()` 和 `publish_prepared()`，不接管既有匯入、不啟動 Worker、不讀取 URL、不串接上游、MinIO 或 Render，也不修改資料庫 schema。供應商 adapter 未定案；未來只能餵入從受信來源取得且已設傳輸上限的 streams。

## 初版驗檔範圍

| 項目 | 已驗證的初版子集 |
|---|---|
| GLB | 2.0 單場景靜態內嵌三角形；檢查 chunk、buffer、accessor 及索引範圍、有限座標、節點關聯、內嵌 PNG/JPEG 紋理與幾何／像素預算。不依賴 native renderer，也不聲稱檢查 CAD 精度或工程可用性。 |
| URDF | 已展開 URDF：單檔 primitives 封裝成確定性 ZIP，XML 原文不改；或收存原本 ZIP 位元組，包含一份 URDF 與相對／package 路徑唯一可解析的 GLB、binary STL 及 PNG/JPEG 依賴。檢查 links/joints 和引用，僅接受此白名單。 |
| 六視角 | 恰好 `front, back, left, right, top, bottom`，依檔案內容辨識並完整讀取 PNG/JPEG，禁止被缺圖、額外 `iso` 或錯誤路徑當作成功。方向真偽仍需上游契約與不對稱真實模型驗證，不能從圖名推定。 |

生成子集刻意比既有手動匯入窄。不承諾 DAE、OBJ、ASCII STL、Xacro、7z、壓縮 GLB、動畫或其他未驗證格式；沒有更改既有匯入對這些格式的行為。預設模型 32 MiB、單視角 4 MiB、整包 56 MiB、每圖最長邊 4096／最多 1200 萬像素、六圖合計 4800 萬像素；URDF ZIP 展開最多 64 MiB／256 個項目。此同步解析器尚未接入 async 正式路徑；接入時需獨立限制驗檔 CPU、記憶體及取消／關機行為，不可直接塞進 ASGI event loop。

## 物件條件寫入

1. 全部檔案通過本地驗證後，依模型、六圖 bytes 各算 SHA-256。以同資產的 `delivery-manifest.json` 原子 create-or-same，固定檔名、內容類型、大小及 digest。先寫 manifest 防止重試把兩個上游結果混合在一起。
2. 逐檔原子 create-or-same。每個 key 不存在才建立；已存在則須確認**實際內容**摘要相同，不以自填 metadata、一般 ETag 或 HEAD→PUT 模擬條件寫入。網路結果不明可重試同一套檔案。Digest 不同停止，不覆蓋；SQL 資產仍不可見，留待核對。
3. 只有收齊回執後，Worker 才能以既有 fence 提交 `pending_review`。部分物件可以在 staging 存留給重試；不因中間錯誤刪已建立物件。

`AtomicObjectStore` **只是契約**。測試採單鎖的記憶體 storage stub，驗證服務應有的行為，並在真實 PostgreSQL 驗證失敗不出現在 `pending_review`。現有 MinIO Python `put_object` 未提供已驗證的條件建立路徑，且未在目標 MinIO 驗證 API／並發／斷線行為，故此次不實作部署用 adapter。MinIO 仍是正式放行阻擋；必須在目標 SDK/版本實測原子前置條件、衝突校對以及 ambiguous retry，不能用 stub 通過代替。

```bash
python -m pytest -q tests/test_generated_delivery.py tests/test_generated_delivery_pg.py
```

後一組需設定 `WORKSHOP_PHASE1_TEST_DSN`（可丟棄 loopback PostgreSQL）；未設定時跳過。
