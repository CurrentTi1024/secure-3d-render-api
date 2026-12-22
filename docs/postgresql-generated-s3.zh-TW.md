# 生成資產的 S3／MinIO 條件寫入 adapter（未接正式）

這個 opt-in adapter 只處理 normalize 後的生成資產 bucket 與 canonical keys，不替換現行 MinIO client，不接上 API、Worker、模型上游或正式資料。依 [Boto3 PutObject](https://docs.aws.amazon.com/boto3/latest/reference/services/s3/client/put_object.html#ifnonematch) 的公開 `IfNoneMatch="*"`，由 boto3 1.45.5／botocore 1.45.5 處理 SigV4、請求體與 TLS。沒有自行簽名、低階 SDK hooks、HEAD→PUT 或無條件覆寫。

| SDK 回應 | 行為 |
|---|---|
| 200 | 單一、帶條件的 PUT 成功。 |
| 412 + PreconditionFailed | 以 GET 讀現有物件。先比 ContentLength，不符立即關閉；符合才用最多 64 KiB 的區塊計算實際 bytes 的 SHA-256。相同才結束，不採信 ETag 或自填 digest metadata；不同停止、保留既有 bytes。 |
| 有效 409、超時、暫時性 5xx、412 後物件消失／讀取不完整 | 結果未知；邏輯呼叫者只能重試**原本 immutable manifest／payload**。SDK 設單次，不偷偷重送。不把 GET 401／403 當作物件不存在。 |
| 不支援操作、非預期回應或權限問題 | 拒絕封存，讓資產仍不可見，不做相容退化。 |

傳輸來源從可信部署配置提供，不接受使用者 URL；預設強制 HTTPS 與憑證檢查，可提供私有 CA。只有 disposable loopback 測試可允許 HTTP。業務資料另有模型／圖片 budget，adapter 再限制 key、bucket、bytes 與 media type（模型 32 MiB、單圖 4 MiB、manifest 16 KiB）。每個 Worker process 建一個 adapter：預設最多 2 個同步 SDK calls、等待容量 3 秒、連線 3 秒、讀取 5 秒、呼叫端整步 20 秒。取消或逾時只結束等待，直到 SDK thread 真正退出才歸還容量；`aclose()` 回 False 表示尚未 drain。不能把 thread 等待上限當作外部 I/O 被硬切斷。部署必須另設送收網路上限、協作式 stop、Pod termination grace。

**仍是放行門檻**：在目標 MinIO 版本、內網反向代理、CA 與實際適用 storage role 上，驗證兩筆同 key 競寫只一個 200／另一個 conditional conflict；異常斷線後重播只補缺檔；其他寫入者不得在本 namespace 無條件寫入或刪除生成資產。不可因 AWS SDK 有參數就假定所有相容服務及代理都保留 precondition。本 checkout 無正式動作。

測試：`python -m pip install -e '.[test,atomic-storage]'`，執行 `python -m pytest -q tests/test_atomic_s3.py tests/test_generated_delivery.py`。要額外驗證 disposable MinIO，設 `WORKSHOP_ATOMIC_STORE_TEST_ENDPOINT`（僅數字 loopback IP）、`WORKSHOP_ATOMIC_STORE_TEST_ACCESS_KEY` 與 `WORKSHOP_ATOMIC_STORE_TEST_SECRET_KEY`，可選 `WORKSHOP_ATOMIC_STORE_TEST_CA`，再執行 `python -m pytest -q tests/test_atomic_s3.py -k live_loopback`。只建立及清理測試專用隨機 bucket；不提供未隔離的正式端點。沒有設定時狀態是「未測」，不是通過。

## Worker、PostgreSQL 與 MinIO 同一輪端到端驗證

用**同一個測試程序**同時設定上述 MinIO 變數與 `WORKSHOP_PHASE1_TEST_DSN`（指向可建立臨時資料庫的隔離 loopback PostgreSQL），再執行：

```bash
python -m pytest -q tests/test_generation_real_storage.py
```

這一組只 stub AI（不連 Renderer、正式 API 或模型供應商）；使用真實 GLB、PNG/JPEG 與實際 boto3／PG。兩個案例各使用獨立臨時資料庫與隨機 bucket。檢查未完成只在 staging、上游確認終態先釋放 AI slot，並在 back 視角已由 MinIO 寫入後模擬回應遺失。相同結果重試時既有 4 物件回 412，只補 4 個缺件，六視角內容和 digest 驗證後才進待確認；不同輸出在 manifest 衝突時中止，保持 staging 不可見、無任何覆寫。兩個環境缺一時測試跳過，不視為正式 MinIO 已通過。

### 2026-12-22 Windows 隔離驗證

- PostgreSQL 16.16（Debian 16.16-1.pgdg13+1）；MinIO `DEVELOPMENT.GOGET`、Go 1.24.13（linux/amd64，本機快取映像 `workshop-v2-minio:2025-10-15`，映像 ID `c2b6f65ddd3b`）。
- 兩項測試皆執行：同一結果在部分寫入後補齊，以及內容不同時拒絕覆寫。實測 `2 passed in 10.22s`，測試容器已移除。
- AI 使用替身，沒有驗證正式上游 POST、官網身份或正式 MinIO 版本與權限；此結果不代表可上線。
