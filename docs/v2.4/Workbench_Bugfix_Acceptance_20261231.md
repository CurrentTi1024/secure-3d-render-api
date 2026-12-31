# 2026-12-31 Workbench 問題整改及五輪驗收

## 範圍與取捨

前一組 [73 項限制決議](Workbench_Restrictions_Decisions_20261230.md) 保持生效。本輪新增公司實際操作回報，應以從入口操作、真正結果與完整資料流為準，而非只驗 DTO 或靜態截圖；獨立五輪中每輪重新開始，發現錯誤修正後重跑。公司正式 SSO、Provider 仍須公司實機驗證；隔離合成 Provider、實際 CPU Render、實際 PostgreSQL／S3 儲存及真實 Chromium 分別標示。

| 編號 | 問題 | 決議與驗收 |
|---|---|---|
| 09 | URDF visual GLB 模型斷節，ISO 可能重疊掩蓋、正視圖暴露 | 原廠 11 型號實際 77 張七視角與 78 個 visual links 完整；原廠模型轉成標準 Y-up GLB 後現有 runtime 重現大間隙，不是缺 triangle。比較完整且多連桿一致的真實 collision 證據才局部逆轉換；缺證據或 legacy GLB 已正常保留原狀、日誌提供理由，不拒絕任何合法檔案。須驗原始／標準／legacy 各 11，7 視圖、關節、assembly attach/export，原檔 SHA 不變。公司具體原始 ZIP 尚未提供，不能宣稱逐 byte 等同。 |
| 10 | 編輯區 camera 旋轉方向反向；平移與最終圖不一致 | 相機水平拖曳為 azimuth -dx、垂直 +dy，平移 camera center 反向。選定組裝物件用原有 right/up 與 object pose；用不對稱實物 marker 的畫素位置驗證左右/上下及連續操作。 |
| 11 | 原本 Canvas 2D 中間過渡消失，操作後瞬間閃現 | rAF 合併在已驗 PNG 做像素平移／旋轉 affine 近似，selected layer 與 background 合成；非精確 3D，不重新推理被遮擋面；放開才發正式 Render，匹配最新 request decode 完成後取代。取消／舊回應／resize/切頁不蓋新結果。沒有原始 GLB 到一般前端、沒有逐 pointermove 發 API。 |
| 12 | 單體編輯中左側無法新增、裁切等禁用不提示 | 單體校準/裁切仍保存單一原資產；可瀏覽來源，另明確「加入組裝」使用既有新組裝 route 並保留原物件。不混改原單體；真正權限/格式/功能 flag/dirty/等待狀態由可 discover 的提示說明，hover、focus、click、keyboard，禁用不寫入。 |
| 13 | 跨三倉 CI、PG/MinIO、既有功能回歸 | 已在分支推送前一批，修正 CI 發現的語系 beforeunload、背景影片 retry 等待競態、PG make_interval 顯式型別；最終需 pin 精確三倉 SHA 重跑。 |
| 14 | 快速打點或其他預覽誤觸發原生圖片拖出 | 預覽圖片與標記 surface 禁用原生拖曳及選取，不阻止真正 Files drop、時間軸、正常點選、多圖切換和 editor pointer capture。 |
| 15 | 七視角主圖放大功能遺失 | 左主圖右上角全屏圖示與可存取名稱，七視角選擇保留，Esc/退出返回原選圖，桌面和手機、無裁截；保留 PNG-only。 |

## 五輪驗收計畫（每輪重置隔離資料、瀏覽器與關鍵服務狀態）

1. 實際導入：逐型號原廠包、GLB standard/legacy，驗入庫 manifest、原檔／7 PNG bytes & SHA、角色、可見/未發布、逐圖視覺比對，不用實際公司資料。所有可能的錯誤要分別留證。
2. 實際使用：單體查看、七視角 ISO 首項、主圖放大／退出；新組裝種子、second model、拖曳方向、畫布中間 raster／最後 Render、切換/復位/關節、裁切前後、存儲、重開、資料表／物件正確，不任意回退至舊 snapshot。
3. 建模：單圖、多圖及影片各自打點、快速點選+誤拖、擦除／undo／redo／清空、影片 VFR 實際暫停幀、buffered upload/preview、播放 masked MP4、超時／重試、命名／有效圖像，正式生成 job 不重複／不送錯配選區。
4. 業務：動態 timeout／旗標／重試、已授權 attempt 快照保持、完整 callback、資產保存及清理、未授權／唯讀禁止直接 API，原始格式／容量安全／異常 file 等。
5. 逐頁驗證桌面及手機，實際 hover、點選、focus、disabled/pending、錯誤訊息、動效與最後權威結果；文件及接口同步。

## 實際結果

### 已完成的獨立五輪專項（隔離環境）

| 範圍 | 逐輪結果 | 實測證據與邊界 |
|---|---|---|
| 原廠模型與軸向 | 33/33、33/33、33/33、33/33、33/33 | 11 型號原始、Y-up、legacy 三版本共 165 個真實 native Render 案例、1,155 張七視角、165 個關節/組裝 frame；770 張變體 alpha 逐像素等於原廠同輪，924 張跨輪 PNG SHA 完全一致，無 clipping。完整 Render pytest 402/402。 |
| 編輯器動態 | 11/11 × 5 | 真實 Chromium + private VTK Render，45 手勢、5 取消、5 stale resize；每個手勢三個不同中間 raster、拖曳期間 0 API、放開後 1 次 native Render；三維精確畫面取代 2D 近似，非原始 mesh 傳輸。 |
| 禁用原因與裁切 | 5/5 專項 | Chromium 逐輪重開，單體/組裝、操作原因、hover/focus/click、禁止寫入；另兩次完整裁切測試及最終文案回歸。 |
| 標記、影片、多圖、七視角 | 三套 suite × 5，15/15 | 220 張原始截圖，五組逐輪視覺組圖；真實 Chromium click/drag/keyboard/Files、VFR media、masked 播放、16 圖順序、full screen/Escape/focus，Provider 回應為 fixture，真人模型生成未測；另有原廠 UR5e 真實 Render PNG 供 gallery 顯示。 |
| Worker/PG runtime | 13/13 × 5，65/65 | 真實 PostgreSQL 16.10； migration、DB hot config、新舊任務期限、固定重試終點、狀態，無跳過；額外 legacy backfill snapshot 和 DB 22 項 scenario 通過。 |
| 前端整合 | 114/114 | TypeScript、format、unit、production build，無失敗/skip。 |
| 實際模型端到端 API | 五輪 11/11 × 5，55/55 | 實際 Chromium Workbench upload/publish/detail/member preview + PG + S3 + native Render，55/55 原 ZIP SHA、385 個 private preview object、110 張關節前後圖、3,283 實際 API 呼叫；385/385 原始 PNG SHA 與 385/385 browser canvas SHA 與第一輪逐一一致，逐次點選 7 視角及全屏並復原選取；本地 genuine SeaweedFS 4.59 S3，不宣稱為 MinIO；官方 MinIO 在隔離環境因網路介面列舉權限無法啟動，真 MinIO 使用遠端 CI 另外驗證。 |

每輪 scoped suite 不是整個公司平台的五輪正式上線簽核。實際瀏覽器→同一 API/PG/S3/Render 的 11 型號導入已完成五輪；中途中斷的第四輪不計入，重新建立獨立 PG/S3 及 browser 再從第一個型號完整執行第四輪。最後跨三倉 CI 仍待精確 pin 重跑，單獨填報。公司具體 SSO、Provider 推理以及原始公司 ZIP 仍未接入；不將 fixture 或公開模型等同正式系統。 已存在的舊七視角 PNG 不會隨 Render 版本自動變更，需要在部署後用原始模型重建預覽，保留原檔及既有業務識別，勿直接清除原始物件。

### CI 與跨版本瀏覽器發現（00:46）

- Render GitHub CI 52790547281 完整通過；前一批 API CI 52789290178 真實 OAuth2/PG/MinIO/Render 全通過（synthetic CAD Provider）。新的 API CI 52791323817 真實 PG/MinIO/Render 475/475 通過；整合 OAuth2 browser 測至單圖、多圖、影片 masked 播放、Text、job retry、FB_ngon 保存與重開，因原測試仍等待舊 selected-layer CSS translate 而未通過新的 Canvas2D drag 驗收，須使用新點陣可見變化及 exact authoritative frame 的驗收條件，保留零 drag API 和原資料斷言。
- FE Chrome 159 CI 52791123376 抓到 VFR 倒退定位等 frameIndex 等待錯誤；本機用同版系 Chrome Headless Shell 159.0.8154.112 重現舊邏輯晚 seeking 清除已呈現 PTS (無第二個 rVFC) 的確定事件競態，已修。五輪全 suite `v24-contract-hardening` 5/5，另 Chromium158 一輪、十項相關 unit、完整前端 114 unit、Prettier、TS、build 成功。保留 .25 秒實際呈現幀/outbound 的原案例驗收；.21/.71 明確 PTS 須嚴格 2/6、4/6。官方 CI .58 完整版在雲端本機 socket 受限，須遠端 rerun，未新增 provider restriction 或 contract 字段。

### 11 個型號端到端原廠資料
UR5e、UR7e、UR8 Long、UR18g-950；TM30SFT、TM30S、TM25SXFT、TM25SFT、TM16；FANUC R-2000iD/210FH、R-2000iC/210WE（手寫型號推定候選，不能冒稱公司原檔）。每輪獨立資料庫／S3 bucket，五輪 55/55 真實頁面導入＋獨立資料稽核；每次 7 視角、全屏、關節變化、未發布不可見、發布後會員可見、原件 hash 不變。原廠模型及 screenshots 不提交 source repo；獨立驗收包含每輪 UR/TM/FANUC 所選視角的實際頁面截圖、關節圖、CSV 和 SHA 稽核。

## 18:27 後五位獨立評審與追加全量驗收

評審基準：API 42317206、Frontend e0ee1033、Render 3872b4b1；三倉精確 commit 的 CI 分別為 52945069174、52944510396、52942987512，均成功。五位不同專長評審核查獨立證據後共同決議，不以 CI 通過取代實際業務邊界。

| 評審範圍 | 決議／風險 |
|---|---|
| API 契約 | Image/Text 既有 provider wire 不改；L8 0/1 的無歧義 mask 可無損轉成 0/255；不盲猜灰階閾值。Text 新 UI 預設 URDF ZIP，既有 GLB 格式兼容保留、包內安全附件原檔保留。 |
| 任務與並發 | 限定排隊取消、終態刪除；截止後不可用晚到直接回呼重啟；可信 MinIO receipt 必須在截止內寫入，重鎖驗證；GC 設定無效不清理。 |
| 3D 幾何 | 七角成對預覽同意；原點防跳位不得直接解除；固定 authored anchor 需要貫穿 Render/組裝/量測/保存/reopen，尚需獨立功能驗收。可選材質擴展已驗，不宣稱所有幾何擴展可裁。 |
| UI/UX | 左鍵旋轉、右鍵平移、滾輪縮放及 Canvas2D 暫態與真 Render 對應；多圖無獨立開關；檢查 hover/disabled/連續操作、刪除過期確認、mask 放大。 |
| DB 與發布 | 0023 必須確定三 runtime scope 齊全才搬移；失敗回滾不丟舊設定；單行廠商連結、共用配置無重複、三倉同版本部署。 |

| 追加事項 | 驗收入口與預期 | 最新修訂驗收狀態 |
|---|---|---|
| 多圖預設可用 | context → 單/多/影片、16 張；刪除舊 DB/環境開關；唯讀仍無生成權限 | 前端 Chromium 多圖 suite 通過，PG 既有專項通過 |
| 單圖 422 | 實際 multipart HTTP → Workbench → PostgreSQL；PNG/JPEG、EXIF、0/1、0/255、灰階、空遮罩等 | 先復現 0/1 拒絕，後證實無損轉換、SHA 及入隊；原公司錯誤原因仍未確認 |
| 廠商連結 | 單一 JSON 陣列、更新 DB 後列表即反映、不破壞 ID/順序/停用 | PG 既有專項、待新提交全量 CI |
| Job runtime | Image/Text 個別 retry、timeout；缺 scope 遷移原子中止；無效 GC policy 不刪檔 | 真 PG regression 通過 |
| 3D editor | 旋轉、平移、wheel、reopen、renderer stale race | 上一精確提交 Chromium/VTK 已驗；本輪全量回歸 |
| Surface cut preview | ISO 首項；七角同角度前後對照、失敗回退、token | 上一精確提交真 Render 14 PNG；邊緣改原點及未驗幾何擴展不冒稱支援 |
| 任務管理 | 權限、狀態、取消、刪除、已保存軟刪、GC、並發及晚期回呼 | PG 追加截止、receipt timestamp、租約防護已驗；真 MinIO 由新 CI 驗 |
| TextCAD 驗收 | 分配的一模型七圖，實際 bytes/type/hash/ZIP 入口/依賴；其他安全附件原樣保留，不固定 PNG 尺寸 | 真正上游未接入；隔離 provider、實際資料／Render CI，獨立釐清契約 |
| 全平台視覺與交互 | 路由、權限、圖片影片、任務、editor、資料庫、S3、真實 Render、導覽及 UI 全量 | 新精確 SHA 端到端 release gate；不將單元或 mock 當公司生產驗收 |

必須分開標示真實公司環境、真實開發服務與合成 provider。公司 Windows 不操作；公司 422 具體 response、原始 GLB 與同事實際生成服務仍不可由公開開發環境取得。新提交的三倉 CI 必須重新查詢，通過且未解決設計邊界明確列出才合併。

- 最新隔離 PostgreSQL 全量：631 passed、12 skipped（未接外部整合服務），4 subtests passed；Browser 多圖／單圖 0/1 預覽放大及任務刪除過期確認已通過。Docker 在本地隔離環境不可用，正式 Compose/MinIO 由新遠端 CI 驗證。
