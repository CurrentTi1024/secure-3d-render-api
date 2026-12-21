# 第 2 階段（部分）：PostgreSQL 任務儲存層

這一段只新增可獨立測試的 `GenerationQueue`，未接上現行 API、Job Worker、模型供應商、MinIO 或 Render。Phase 1 遷移不變，舊專案與任務資料不搬移。

- 建立任務原子提交 job 與 attempt。以隊伍、操作者和請求 ID 冪等，同 ID 不同 fingerprint 回衝突；fingerprint 必須由呼叫端以驗證後的請求計算。
- 新派送先鎖單一 runtime config 列，再從 PostgreSQL 取時、查 per-worker/全域 AI 占用和 rolling window，領取用 `FOR UPDATE SKIP LOCKED`。同一個 Pod 用穩定 owner ID；租約接手不改 AI slot owner。admission 設 0 不暫停查結果或收檔。
- `claim()` 傳回短步驟租約和 fence；每次寫回比對隊伍、當前 attempt、state、owner、fence、租約期限。租約過期的 `submitting` 只重領為 `reconcile`，不得再送。ACK 不是完成，不釋放占用。只有驗證過的上游終態可呼叫 `provider_finished()`；此交易先釋放 slot，收檔／使用者確認均不占 AI 名額。
- 收檔前持久化穩定資產 ID 與 canonical key。六視角和模型驗證、儲存完成後，由呼叫端把 metadata 交給 `delivery_succeeded()`；僅現行 fence 可在同一交易把 job 登記為 delivered、資產改為 pending_review。收檔重試不建立新 attempt，終態失敗人工重送仍保留同一 job ID。
- DB session 不跨呼叫端 I/O。這段不提供 provider/MinIO 實作、憑證、通知、取消或人工對帳介面；不能把本地 timeout 當上游已停。呼叫端仍要驗證回調與 provider task 關聯、執行真實模型／圖片驗證及 MinIO create-only/checksum 寫入，為收檔設置本地工作量上限，以及確認關機、觀測與 staging 契約。不能因 SQL fencing 已通過便宣稱防護了物件儲存。
- 真實 PostgreSQL 驗證：依 [第 1 階段執行說明](postgresql-phase1.zh-TW.md) 設定隔離 loopback 測試庫，執行 `python -m pytest -q tests/test_generation_queue_pg.py tests/test_postgresql_expand.py`。在途 provider 使用行程內 stub，不觸發外部服務。
