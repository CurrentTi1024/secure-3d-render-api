# 第 2 階段（部分）：AI Worker 執行器

`GenerationWorker` 將 PostgreSQL queue 的短步驟交給注入的 provider／delivery 介面。沒有 executable、K8s 接線、API 改動或真實模型供應商串接。部署前不可把這段程式視為已開啟 AI Worker。

- `VerifiedTerminal` 僅由未來**已驗證來源、請求關聯和終態**的可信 adapter 產生；runner 還核對持久化 provider request ID、已綁定 job ID 及合法終態。Type 並非簽章，也不能用 JSON 字段、前端通知或普通 ACK 來建立。上游「確定未接收但沒有 job ID」的可驗證證據格式尚未定案：一律保留 AI slot、排入 reconcile，不自動重送或釋放。供應商 adapter 不可自行 retry submit，包括 SDK retry。
- 有驗證的上游終態先獨立提交釋放 AI slot；只有下一個 collecting step 才能檢查／取回檔案。收檔 adapter 必須有 實際檔案大小及解包限制、真實模型與六圖驗證、受信任的來源與原子 create-only／checksum 校驗。Runner 另外要求預覽 key 恰有標準六視角、擴展名 `.png`／`.jpeg`，且都在本資產的 canonical prefix；模型大小與 SHA-256 格式也在 runner 與 PG 發布邊界共同驗證。已保留的 staging 路徑或格式有衝突時，在相符 fence 下標記收檔失敗，不反覆領取或寫出新物件。目標 MinIO 的發布驗收另計。
- 本地 slots 限制同時跑的 I/O 短步驟，不等於持久化的 AI admission。每步先驗租約，heartbeat 失敗則取消本地工作，並且 DB 永遠再驗 fence。DB transaction 不跨 adapter I/O。unexpected provider exception 只排確認；unexpected 收檔例外有界重取；DB 失敗不猜測提交結果，也不記錄錯誤 payload／憑證。
- 呼叫端收到 SIGTERM 後設置 stop event，停止領新工作，已在執行的短步驟可在有限時間內收尾；到時取消，已交給 adapter 或無法證明未送出的 slot 仍保留，接手靠租約到期。若 SIGTERM 發生在本地 runner 排入 adapter 工作之前，才可用仍有效的 fence 原子撤回未送出的 reservation，退回同一 job／attempt 並撤銷該次 admission window 計數；過期、異常退出或送單不明不執行撤回。Adapter 必須提供合作式取消和實際 I/O timeout；不遵守取消的 untrusted blocking I/O 仍需由 supervisor 按 termination grace 強制停掉，不能指望 Python task 殺死外部工作。任何在本地放棄或逾時後才返回的 ACK 不被接受。
- 壓測、K8s process/signal wiring、上游 POST 及六視角格式、授權對帳、MinIO 驗收仍留在之後。測試只用真正的 loopback PostgreSQL 與行程內 adapter stub。

```bash
python -m pytest -q tests/test_generation_worker_pg.py tests/test_generation_queue_pg.py tests/test_postgresql_expand.py
```

以 `WORKSHOP_PHASE1_TEST_DSN` 指向可丟棄的 loopback PostgreSQL 測試環境；未設則 PG 測試跳過。
