# Robotic Workshop 分段實作與驗收紀錄（2026-12-22）

**狀態：隔離 staging，尚未符合正式切換門檻。** 不假設公司正式 AI、SSO、MinIO 或參賽報名契約。舊入口不切換，不將 staging 的固定測試身分掛到正式服務，不讀取任何正式資料。此文件記錄實際程式與已跑測試；不代表「零 bug」。

## 實驗與測試證據

| 範圍 | 已測條件 | 結果 |
|---|---|---|
| API 完整 regression（含舊入口） | fcab34e（獨立審查修正後）；實際隔離 PG 19.0 beta、舊與新 loopback Render，VTK 9.7.3 / Mesa EGL llvmpipe；測試 AI / 身分 | 190 passed, 6 skipped, 4 subtests；39.06 s |
| Windows PG＋MinIO | 最終審查 tree ba7a14a2652e497789148d98e2c343d974795270（fcab34e）；PG 16.16、開發版 MinIO DEVELOPMENT.GOGET；真實 S3 條件寫入與讀回 | 26 passed；15.32 s；無跳過、無正式 AI。含新 dispatch fence 5 項。另兩客戶端同舊 ETag：200 / 412，讀回成功寫入者 bytes（只驗 CAS，未實作 overwrite） |
| Render | 39dd247，實際 Uvicorn / VTK EGL llvmpipe；僅互動 POST，不加入 PG job | 88 passed；5.48 s |
| 前端 | 871e39f 後獨立修正 ef653ad；Axios、18 語系 key 覆蓋、Production build，實際 Chromium（API stub） | 29 unit PASS、Chromium PASS |
| 前端 → PG | API 7f517a0，FE c102a64；真實 Chromium、Vite 同源代理、Uvicorn、PG；圖片與登入為測試替身 | 真 HTTP 51 個回應；隊伍隔離、六視角、決策、提交與重試 PASS。fded3ad/ef653ad 最新實測 55 個生成 HTTP 回應及模型清單、軟刪和 demo 路由；真 PG 保留刪除資料列 |

上述數量有重疊，不可相加當作獨立測試總數；PG19 測試版與 MinIO 開發版不是正式環境版本承諾。CPU GPU 百萬面壓測仍需正式資源與真實模型。

## 30 項可追溯審查

「隔離通過」= 明確驗證該子場景，不代表正式契約或完整功能通過。「部分」= 尚有未測或未完成的必要情境。以架構文件的驗收編號為準。

| # | 狀態 | 對應證據與剩餘門檻 |
|---:|---|---|
| 01 | 隔離通過 | test_generation_reads_pg：不同 event 空間及 scoped workspace 查詢。 |
| 02 | 隔離通過 | 預設隊伍、管理員顯式隊伍；測試身分非正式 SSO。 |
| 03 | 隔離通過 | 真瀏覽器／HTTP 未授權 teamId 拒絕。 |
| 04 | 隔離通過 | 顯式他隊唯讀，寫入 code403；後端不依賴隱藏按鈕。 |
| 05 | 部分 | Chromium 切隊及失敗查詢不保留舊操作；整個 editor/draft 尚未切換。 |
| 06 | 隔離通過 | PG 複合 FK、review/preview 查詢 workspace 條件。 |
| 07 | 部分 | 舊 editor 回歸；新 normalized 組裝參照與合法共用庫需完整串接。 |
| 08 | 隔離通過（文字） | 同 request ID/actor/payload 併發只一筆；影像上傳未接。 |
| 09 | 隔離通過 | 同 job ID 重試，attempt fencing；失敗與遲到寫入保護。 |
| 10 | 部分 | 真 PG 競搶及 config row lock 測試；尚未做四個實際 Pod 壓測。 |
| 11 | 隔離通過 | 滑動窗口、per-worker/global cap，PG DB clock，0 admission 暫停。 |
| 12 | 隔離通過 | Provider ACK 不釋放。 |
| 13 | 隔離通過 | terminal 先釋放，MinIO 交付及待儲存不占 AI 名額；真上游需驗。 |
| 14 | 隔離通過 | 逾時／ACK 丟失不盲送；正式 idempotency/reconciliation 尚需契約。 |
| 15 | 部分 | lease/fence 及優雅退出驗證；未送出前的 graceful stop fence 已修正並跑 PG 回歸；實際 K8s SIGTERM 仍未驗。 |
| 16 | 部分 | 已驗證終止/重試判斷；正式取消與 upstream race 未串接。 |
| 17 | 未驗 | 回調契約、來源驗證、重送與亂序。 |
| 18 | 部分 | 六個 PNG/JPEG 格式、名稱、限制與真 S3 bytes；方向正確性需真上游非對稱模型。 |
| 19 | 隔離通過 | stub AI＋真 PG/MinIO 收檔續傳，不重送也不調 Render。 |
| 20 | 隔離通過 | 中斷後資料 staging 不可見，manifest 衝突拒絕。 |
| 21 | 隔離通過 | save/discard row lock，同一決策重送冪等，反向衝突。 |
| 22 | 部分 | PG overwrite reservation；實際目標 MinIO If-Match、ETag/recovery、完整 editor 接入未完成。 |
| 23 | 部分 | soft delete PG 記錄與 object key 留存、前端消失；舊組裝及清理 policy 未切換。 |
| 24 | 隔離通過 | common config CRUD/restore/slug、group 鎖、admin 角色，未接官網 SSO。 |
| 25 | 部分 | Robot Library facets & draft/publish/unlist 真 PG + 受控 adapters；multipart 安全邊界已補並測試；真 importer / S3 / admin 網頁尚待完成。 |
| 26 | 部分 | 真 PG pool bounded/recovery、worker config；4 Pod+ rollout 連線預算需驗。 |
| 27 | 隔離通過 | pool timeout、交易 rollback、遠端 I/O 不持有 SQL session。 |
| 28 | 部分 | fresh/legacy shape migration、重複與不相容阻擋、fixture inventory；無正式 schema adoption/rollback。 |
| 29 | 部分 | staging POST / Axios / 私有 binary；舊路由保留，正式全面切換與 image upload 未驗。 |
| 30 | 未驗 | 真三服務＋官方 AI/SSO/MinIO＋壓測/CI、正式放行、遠端 main 合併皆未執行。 |

## 依序完成，而非提早合併

1. 已修正獨立審查發現的競態、回應大小與 multipart 邊界，重新跑完整 suite。Windows 最後一輪 reviewed tree 26/26 通過。
2. 對接正式 AI POST 生成、狀態查詢與模型＋6 個視角的回傳，以及官網受信任的身分／賽事、隊伍和管理員權限；取消與查詢須能權威確認上游執行是否終止。
3. 接入影像/影片私有輸入、模型存量遷移、normalized asset 匯入／組裝／尺寸／互動 Render 與 Robot Library 真實驗證及存儲。保留既有版本引用語意，不猜映射。
4. 目標版本 MinIO 條件覆蓋與復原實驗、4 Pod 壓測並驗證生產連線預算；完成三倉 CI、審查與新分支 push，再依放行門檻合併 main。GLB 裁切/挖孔獨立後續分支，不提前開始正式功能。
