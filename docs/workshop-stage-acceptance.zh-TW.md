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

## 2026-12-22 第二批隔離驗收

- Render commit `bbe16413`：單核 VTK EGL llvmpipe 真 HTTP 合成 999,698 面中位 761ms，平均 0.768 CPU-core-s，峰值 RSS 658 MiB；兩個獨立 GLB 1,499,698 面 1,035ms、1.050 CPU-core-s、722 MiB。4 Pod 若各實得 1 CPU，保留 40% 餘裕的估算為 3.13 或 2.29 RPS；只實得總 0.4 CPU 則 0.31 或 0.23 RPS。非叢集 SLA、非真廠商模型實測。
- API `9b28c7b` exact：隔離 PG19 beta、真 loopback VTK、SDK controlled storage，針對新 catalog、team import、Assembly、Worker 與相關邊界回歸 **73 通過，3 跳過**（缺真 MinIO），28.18 s。舊 HTTP 完整 suite 的 190/6 是先前 `fcab34e` 的結果；其後一次完整重跑卡住已中止，不能冒稱最新完整 suite 通過。
- FE `09a64f3`：30 unit、production build、Chromium fixtures 通過。真 Chromium→Vite→Uvicorn→PG→VTK E2E exact `9b28c7b`+`09a64f3`+Render `bbe1641`：GLB 與可動 7z 匯入，受保護的模型 metadata、選取、真 VTK 兩點量測、平移、調 prismatic joint、掛載 GLB 至 jaw link、六張真 512×360 PNG、原生組裝儲存，重新整理後讀取已儲存六視角，兄弟隊伍讀取 404。此 E2E 使用不可變記憶體物件替身及隔離登入，不等於 MinIO／官方 SSO。
- Robot Library 真 Chromium/PG/VTK（API `169272e`, FE `263be71`）：實際 ZIP/7z 上傳、分類聯動、遠端新增廠商分類、草稿不可見、明確公開後六圖、滾輪切換、非管理員拒絕；記憶體物件儲存。
- Team Models 真 Chromium/PG/VTK（API `ceadd0e`, FE `06aa319`）：GLB 單體、ZIP 組裝、7z 單體，固定前綴及 soft delete／受保護預覽；另驗已儲存 AI-origin 的六圖，AI 是測試資料，不是新契約服務。
- Windows 新 catalog/assembly 測試因轉移中斷未啟動，未重試；Windows 最後真 PG/MinIO 證據為 `fcab34e` 26/26。現有 Windows Python 無可用 VTK；無正式環境更動。

### 第二批未達發布的項目

1. 正式 AI 新 POST／六視角方向與官網 SSO team scope；影像/影片生成輸入契約尚未完整。
2. 新 editor 在階段版以真 metadata、數字位置/角度／關節與掛載、量測、預覽儲存建立鏈路，但舊 Studio 的完整既有 pointer drag／zoom／草稿／撤銷／重開編輯與覆寫、分頁及原型一比一視覺驗收尚未達成，不切換正式路由。
3. 新 importer/assembly scoped private MinIO 完整鏈路、正式 IAM、覆寫同 key 的 crash recovery（先前僅經 cached MinIO CAS 試驗），真廠商模型/4 Pod p95 load，部署滾動／遷移／CI，待逐項完成。
4. 尚未 push 或 merge 三個 feature branch。GLB 刪面／挖孔在前述版本通過後另開分支。

## 12:03 補充：畫布點選／縮放與原檔覆寫

- API `cf38a8d`＋FE `b0307d1`＋Render `bbe1641` 的真 Chromium/PG/VTK 再驗：在畫布直接點 GLB 與 URDF link，點空白取消。修正選取後圖層偏出畫布的 CSS 問題；滾輪 span 526.876→466.262 mm，取樣 27 個已解碼畫格無空白或 frame ID 倒退。量測、關節、附著、預覽、儲存及 reload 後六圖仍通過。仍用測試登入與 immutable memory store。
- `cf38a8d` 最新小型 PG + 實際 VTK + SDK 受控回歸：9 通過／1 真 MinIO 跳過；同鍵 GLB 替換在 `de5b0aa` 合併版 27 通過／2 真 MinIO 跳過。GLB 替換只允許 canonical AI asset，先驗舊 ETag 與 SHA，再單次條件 PUT、讀回驗新 SHA。結果未知時鎖住資產等待 GET-only reconciliation，禁止盲重送與刪除。此能力仍 default-off，正式 MinIO 尚待驗；沒有幾何編輯 HTTP 或裁切功能。
- 組裝 `/open` 只回傳經驗證的本隊原生 assembly manifest，可保留既有下架／刪除引用；未掛載至可編輯 UI。組裝覆寫需八個物件（assembly JSON、六圖及 manifest）。已記錄固定 key／PG 可見性隔離／條件覆寫與不明結果的 read-only recovery 設計，未實作或開通。
- 新編輯器正在補拖曳，同原 Studio 的完整 pointer/draft/undo/reopen parity 與正式 upstream/SSO/MinIO 仍是 release gates。

## 12:07 拖曳實測以及完整回歸阻擋

- 真 Chromium→Vite→Uvicorn→PG→VTK exact API `b31c80b`、FE `f46137e`、Render `bbe1641`：左鍵拖曳旋轉 [9.119,16.52,2.613]°，右鍵平移 [747.539,130.645,0]mm；Shift＋左鍵平移不改旋轉；旋轉後父連桿的附著物件右拖以 VTK localRight/localUp 推算 [168.66054,-66.79365,-100.48799]mm，真請求 [168.661,-66.794,-100.488]mm。拖曳中無中間 POST 或舊 frame id 替換；pointercancel 與切換視角後放開未送 pose。25 個縮放取樣畫格已解碼且不回退；先前量測／點選／關節／附著／六圖／儲存／同隊 gallery／跨隊拒絕回歸通過。記憶體 object store 與測試登入，不代表目標 MinIO 或 SSO，不能泛化成全 UI 一比一或所有畫面的零閃爍。
- 更晚完整 suite 在 test_async_runtime_role_is_bounded_and_recovers 連線恢復測試達 30 秒後未完成，停止並保留 faulthandler 輸出，原因待定位；不得宣稱最新完整 suite 已通過。上一個已通過完整 suite 為 fcab34e；後續針對性回歸證據與真瀏覽器證據各自有效，仍需要整合全回歸。

## 12:13 完整回歸恢復

- 後續定位出測試架構問題：Node `spawnSync` 阻塞嵌入 PG 的 stderr 讀取；相同 synthetic log workload 同步執行超時，async spawn 讀取正常。原本連線恢復測試用獨立 pg_ctl 檔案日誌成功 8/8。這不是已確認的正式 PostgreSQL pool 缺陷。
- 修正測試啟動器為 awaited async spawn 後，API `b31c80b` 完整真 PG19 beta＋兩套 Render 回歸 232 passed, 9 skipped, 4 subtests in 68.98s。
- 額外加上客戶端 command timeout（17s）、整體 transaction deadline（44s）與有界 dispose；受控 PG 回應中斷實際觸發 timeout，12/12 PG 遷移／runtime 測試及 6/6 重複恢復通過。
- 最終程式 `e28a3b9` 完整實測：**233 passed, 9 skipped, 4 subtests**，57.40s。跳過為需實際 MinIO／其他 opt-in 服務的測試，非正式環境已驗。測試環境如上，正式契約、目標 MinIO、既有組裝同檔安全覆寫及完整產品發布門檻仍未通過。
