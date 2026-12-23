# V2.3 production release checklist（證據放行）

2026-12-23。以下為獨立審查與驗收項目，不代表已完成 30 次正式企業環境部署。Local pass = 實際本機隔離測試或明確標示的替身；任何未完成的關鍵項不得合併 main。

| # | 驗收項目 | 證據 / 狀態 |
|---:|---|---|
| 01 | Fresh schema exactly 9 domain tables | Local pass：final frozen Alembic DDL，真 PG16.16。 |
| 02 | 跨副本 migration 序列化 | Local pass：實際 concurrent upgrade。 |
| 03 | Legacy projects 保留、不能靜默遺失 | Local pass：old nonempty 無部署對帳憑證時拒絕切換；BLOCKED：真目標盤點及 rollback。 |
| 04 | 隊伍身份全域唯一、不加 event namespace | Local pass：team unique、scope 與 path。 |
| 05 | 官方 roster revision、移除/停用 | Local pass：monotonic concurrent sync、同 revision 衝突；BLOCKED：官網實際同步介面。 |
| 06 | Admin 不能自我賦權、顯式跨隊讀寫、不代報 | 前一版 Local pass：fresh 官方 claim 替身、admin audit 非權限源；新增跨隊寫入修正須通過本機完整 gate；BLOCKED：真 SSO。 |
| 07 | 正式啟動不掛 legacy | Local pass：V2.3 factory、schema fail closed。 |
| 08 | 第一方業務全 POST、無 URL ID | Local pass：25 條實際路由、contract path 集合一致。 |
| 09 | code/message/data、HTTP 與 binary | Local pass：嚴格 JSON、body/framing/Origin、缺 token、無效 JSON。 |
| 10 | Axios 與 Token 隔離 | Local pass：真 Chromium、A 不傳 token、C Bearer；BLOCKED：正式 Gateway ACL。 |
| 11 | 圖片原檔 SHA、mask 內容 | Local pass：真 PNG 實際 pixels/尺寸。 |
| 12 | 影片資源、VFR、PTS | Local pass：真 FFmpeg MP4/WebM、非零 PTS、旋轉未確認拒絕、多軌/破損/超時長/超像素/playlist 拒絕；BLOCKED：官方瀏覽器/模型時間軸一致。 |
| 13 | 大檔上傳與認證先於 spool | Local pass：actual byte count、併發限制；BLOCKED：目标網關最大影片長測。 |
| 14 | Job 幂等、原 ID 重試 | Local pass：immutable accepted snapshot、相同 requestId 不重建、衝突 409。 |
| 15 | ACK lost / unknown / same UUID | Local pass：fake provider + 真 PG；BLOCKED：真上游 durable replay/retention。 |
| 16 | 跨 Pod/global/source/local 限流 | Local pass：75 teams、8 Worker identities、真 PG admission。 |
| 17 | Lease 過期與舊 owner 隔離 | Local pass：fence 遞增、stale commit reject、recovery。 |
| 18 | 收到 delivering 或可信終態才 release | Local pass：fake provider + 真 DB；BLOCKED：真 AI 計算完成語義。 |
| 19 | 7 個指定 keys / 格式 / SHA | Local pass：實際檔案；BLOCKED：真模型與六圖質量、正式 producer。 |
| 20 | 私有 MinIO conditional write | Local pass：真本機 MinIO、readback、衝突、遲到寫入 stream ownership；BLOCKED：公司 MinIO TLS/IAM。 |
| 21 | 初次匯入 / 公共庫 / 新建組裝 GC | Local pass：真 PG/MinIO、live duplicate、ACK loss、取消、24h expiry、fence、max16 retired、精確前綴回收。 |
| 22 | 同 assetId 原子替換 | Local pass：完整模型與預覽/metadata、CAS、退休檔案回收、不保留 user 版本。 |
| 23 | 原模型 soft delete 不破壞組裝 | Local pass：真三源 native assembly pin，刪來源後重新渲染及覆寫。 |
| 24 | GLB、原生 URDF、ZIP/7z edge | Local pass：8 種異常檔案拒絕；GLB visual、standalone、ZIP、7z、關節、六視圖。 |
| 25 | 精確關節、尺寸、量測 | Local pass：真 VTK + Chrome 關節和校準；approximate frame 不執行精確量測。 |
| 26 | 路由/18 語言/多隊/操作 race | Local pass：31 單元、targeted Chromium、真 native flow；BLOCKED：完整產品視覺比對和實際官網。 |
| 27 | Render overload 不 OOM | 原 inflight3 真 4RPS 有三 Pod OOM；改1 真測 4RPS 無 OOM、受控503，需目標部署實測。 |
| 28 | 高面數與顯示精度隔離 | 1.5M 靜態來源、3M 可見原始面、<=1M display、質量檢查；exact 限制保持；跨 Pod cold-cache latency 仍待共用 cache。 |
| 29 | Raw bytes/decoded accessor/pixels | Local pass：32MiB 正式上限，38.9MiB test-only 診斷成功但不作全面放行；需 broader target evidence。 |
| 30 | Docker / K8s / 連線資源 | Local images 有驗證，nonroot/limits；BLOCKED：公司 ingress、K8s 配額/持續流量、registry、TLS。 |
| 31 | 設計、ERD、SQL、程式一致性 | 最新 API OpenAPI/MD、PG 九表、七 AP PNG/SVG/Mermaid、route matrix、實際測試記錄。 |
| 32 | 正式 main merge | **BLOCKED**，只在正式上游/身份/MinIO/遷移/性能和使用者場景全部驗證後解除。 |

## 結論

本機已驗證的 feature branch 可以保全和推送 review；外部缺口不得以本機身份替身、假模型結果或短壓測宣稱解決。工廠部署要求長期資源監控、快取與容量策略和正式接口確認。Render 近似顯示僅供互動，原始資料和保存組裝的源檔精度不變。



2026-12-23 最終本機整合驗收：44 passed、0 skipped、78.95s；Chrome 高面數組裝 2,288,200 原始面 → 983,040 顯示面，儲存與 pin 重新開啟成功；9.736s cold frame 不符合流暢交互目標。API / Render image build smoke 通過。維持第 32 項 BLOCKED。

2026-12-23 02:54 最終加強候選版：53/53 無 skip、Render 124、前端 31 與 5 Chrome，實際 PG 遷移守衛、私有 Worker HTTP/PG/MinIO、MinIO TLS+STS/workspace scoped cache、重用組裝與拒絕偽造 scope、模型/六圖/高面數皆通過。跨 Pod 本機 7.80→1.61 秒；shared cache 預設關閉。公司真實上游、既有資料 cutover、K8s/IAM/混合負載與正式官網仍未提供驗收證據，32 項 main merge 保持 BLOCKED。


## 2026-12-23 morning follow-up

- 派工統計改用原有 partial indexes 可辨識的必要列 predicate，不掃描過期且已釋放的歷史任務；SQL 時點固定，舊未釋放 permit 和較長 source window 保留。完整本機真實 PG/MinIO/Render release suite **54 passed, 0 skipped, 94.05s** (1 existing Starlette/httpx deprecation warning)；三個測試容器均無 OOM 並移除。100,010 筆合成資料的獨立 EXPLAIN 比較，55.882ms -> 0.074ms，結果一致，非端到端 SLA。詳見 `queue-admission-performance.md`。
- 前端慢 frame 採每個 editor 一個 active request、只保留最新 pending；Chromium 實際模擬 slow response：X=1 尚未返回期間輸入 10、100，無重疊送出；完成後只送 100。38/38 unit + build、31 frame UI history/pose 測試通過。
- Render 125/125 unit，新增 native URDF metadata cache 隔離、來源變更、eviction、關節姿勢及拒絕超限回歸。原始 mesh / 關節 / exact path 不變。新 Render image 是原本已驗證 runtime 的離線 source overlay，仍須正式 registry 重建驗收。最新混合負載詳見 Render `docs/v23-mixed-vendor-capacity.md`，不要把先前全 synthetic GLB 容量當作多隊伍實際 SLA。
- main 放行條件未變更；正式 SSO/隊伍身分、兩個 AI producer POST 契約、企業 PG/MinIO/K8s 與 legacy cutover 仍需正式驗收。

## 2026-12-23 08:28 UTC+8 — main 程式基線與正式部署分離

使用者最新決定先將本機驗收的 V2.3 候選版推送至三倉 main，再優化剩餘待辦。第 32 項「main merge」在此僅指**程式基線**發布，已取得使用者同意；前述以正式環境放行才可 merge 的限制由此最新決定取代。**這不授權部署公司 PROD**：SSO/roster、兩個真實 AI producer、企業 PG/MinIO/IAM/TLS/K8s、legacy cutover、真實冷暖長穩負載、正式網站與報名的 production gates 全部保持未放行。GLB 編修研究分支不在本次 main。現有實測 API54、Render125、Frontend38（另 build/Chromium）；Render 4×1 CPU/2GiB 暖共享 cache 1RPS 60/60，不能外推冷啟動或正式 SLA。後續項目以 Render `docs/v23-todo-status.md` 為準。
2026-12-23 追加：新增 `.github/workflows/api-v23.yml`，使用固定 Render commit e36ba6b706dad32d69c56487202c18bcaed19942、既有 pinned MinIO build、PG16 image digest 及 disposable loopback、隨機測試憑證執行 `scripts/verify-v23-release.py`；不觸及公司環境。Ruff、本機既有 54/54、YAML/Bash 靜態驗證已有證據，GitHub 首次實跑結果需另行確認，不作 PROD 放行聲明。
2026-12-23 08:41 follow-up：main 程式基線實際已推送（API deedaa3、Render e36ba6b、FE ada76cf）；Frontend GitHub Actions run 51208981842 全部成功。API a912bef 與 Render 5a0ebbb 新 CI workflow 已發布，GitHub Actions 頁面可見定義，首次 run 尚未出現；本機前次 54/125 實測不等於遠端 CI。正式 PROD release gates 保持未放行。