# Robotic Workshop V2.4｜三倉獨立契約與安全審查

**審查基準：** API runtime 1195f36（f566170 僅繁中圖文件），Frontend 352b5d8，Render 1255c56。三倉當時 CI 已通過；本輪不以測試數量代替程式碼及真實邊界審查。未發現經確認的 P0，並非零 bug 宣稱。

> 此為指定歷史基準的審查紀錄（不代表今日預設與 API 形狀）。2026-12-29 最新表面裁切、GLB 保存、影片與多照片功能以 [現行內部 API](Workshop_Platform_API_v2.4.md) 及 [變更與驗收](Workshop_Release_Change_List.md) 為準。

## 1. 已確認的契約與生產機制差異

| 倉庫 | 等級／發現 | 重現（審查證據） | 加固與回歸 |
|---|---|---|---|
| API | P1｜生成 RGB 視角儲存後拒絕 | 合法單幀 RGB 512×360 PNG 由 provider 檢查接受，儲存後誤用僅接受 RGBA 的 Render validator，回 502。 | 生成／儲存公開預覽採共同 provider 規格；Render 私有 RGBA 契約不放寬。真實 PG/MinIO/七視角回歸。 |
| API | P1｜Provider PNG 結尾附帶資料 | 合法 PNG IEND 後附加 bytes，原 ingestion 檢查仍接受；job preview 可能回傳原 bytes。沒有觀察到真實模型洩漏。 | CRC、單幀、IEND/EOF、完整大小及解碼檢查，拒絕 APNG/尾隨資料；生成 job 與 asset 讀取同驗證。 |
| API | P1｜JSON body 接收無整體期限 | ASGI 半段 JSON 等待不結束，無 body deadline；私有 callback 同樣路徑。 | 20s 單調期限、公開16/私有 callback4 個獨立接收槽，解析後釋放，不限制業務或75秒 Prompt Check 等待；明確 408。 |
| API／Frontend | P1｜預設隊伍上下文漂移 | 未指定 URL 隊伍時每次請求重新解析預設隊伍，舊頁面可能將新提交寫入另一合法工作區；非越權但錯誤目的地。 | 舊頁面依已解析工作區傳隱含 X-Expected-Workspace-Id，後端比較而不啟用 Admin 委派；不一致409、兩 header 同時使用拒絕；失效後重新載入範圍，長檢查後再確認。 |
| Frontend | P1｜影片分割 revision 失效不足 | 再次分割後舊傳播結果仍可能使提交按鈕可用；409/410 遇錯 maskPending 可能鎖住選幀。 | 每次新分割清除舊選擇，嚴格綁定現行 object/revision；410 失效提示與重上傳，暫時錯誤安全重放；排序/批次計數/游標檢查。 |
| Frontend | P1｜生成與組裝儲存回執 | HTTP 200 code0 但資料 null 或錯誤 ID/revision 可能被視為成功。 | 驗證真實 jobId、attemptNo、phase、assetId/revision，未知狀態不能顯示成功；重試保留 requestId，in-flight 路由與刷新保護。 |
| Render | P1｜GLB decoded/visible 預算可放大 | 小型合法 GLB 共用 POSITION accessor、20 個可見＋30 個未引用 primitive；Trimesh 真實解析產生50份獨立 buffers；僅數唯一 accessor 不足。 | materialization 前累計所有 decoded primitives、vertices/attribute/texture bytes，包括未引用與重複可見實例；超預算早拒絕。無刻意 OOM 壓測。 |
| Render | P1｜PLY 三角面索引不合法 | 4 頂點 PLY URDF ZIP，face index 99、-99、-1 都曾被解析為可進入 native 的連結幾何。未強行渲染惡意索引。 | 原生 actor 前統一檢查三角形整數索引範圍、有限座標、預算及非空；無效輸入先拒絕，不進 VTK。 |
| Render | P1｜重複 URDF 佈局配置 | pose/scale copies 可能在確認場景上限前展開。 | 在建立重複 native 幾何之前以原始不變統計計算預算，保留原生 URDF 保護與精確量測。 |
| Render | P2｜超長 JSON 數字分類 | 4301 位數 options integer 觸發 CPython ValueError，原回 503 而非無效請求。 | 限制解析整數，對不合法 JSON 回 400/422，不將輸入錯誤偽裝成原生服務忙碌。 |
| API／Frontend | P2｜契約文件與 UI 边界 | workspace header 文件原不完全符合 canonical UUID；部分管理路徑已實作且 allowlist，未提供專用 UI。 | 依實際 UUID 與 header 守衛更新四份契約；現有管理需求以最小實作為主，不為未要求的行政頁新增複雜 dashboard。 |

**待正式部署鑑定：** ffprobe 子程序已有 wall/輸出/像素/執行緒上限；獨立記憶體／CPU process sandbox 與乾淨 env 需代表性 Linux MP4/WebM/4K 解碼實測後定案，不直接選未驗證的限制。PNG 檢查防格式/尾隨異常，不代表可判定惡意授權生成器在有效像素或 ancillary chunk 中的隱寫。正式 SSO、真實兩生成服務、GPU、K8s、長時負載及隔離仍是獨立上線門檻。

## 2. 本輪新增的兩項功能／邊界

- **Text2CAD Prompt Check**：V2.4 既有 text-create 單次提交先異步檢查，新任務固定 URDF ZIP、七張真實 PNG。品質不符 code0 feedback、無 Job；實際檢查不可用則拒絕新提交。檢查時 I/O 有界、不持有 PG 連線或生成 permit，原受理收據優先，通過後重新授權。18語系小機器人追逐動效，未授權實際上游不得假成功。
- **GLB 表面裁切**：只允許已驗證 Image/Video 生成之合規 GLB，透過私網 Render 傳輸、原本／結果同相機受保護雙 PNG、模型 hash/短期 intent/權限/revision CAS、七視角保存；不回傳 GLB 給瀏覽器。2GiB Linux 單 admission、符合預算才允許，預設關閉。實體 Manifold Boolean 因任意生成網格自交、拓撲及複雜材質尚未達正式標準，留研究並不開放產品接口。表面裁切不是實體挖空。

## 3. 交付前驗收狀態

以下為隔離分支實際證據點，**最終融合驗收仍需另記**：

- Render integrated a425321：259/259 單元零跳過；8 實際廠商 URDF 基準/候選解析一致，Go2/Panda 真正原生精確 PNG 與七視角；1M 紋理平面和曲面裁切、重載、來源與材質 hash 檢查完成。
- GLB 專用 API runtime 6f618d7：完整259/259 零失敗零跳過（154.10s），CPU1/2GiB Render fa6e616、真 PG16/MinIO，容器無 OOM 已清理。實際校準後生成模型瀏覽器29次 POST、同 asset revision1→2，七視角512×360，無下載與瀏覽器錯誤。
- API 獨立加固 5acc324：126 focused 及1個明確 S3 opt-in skip；實際追加驗收 24/24 零失敗、零跳過（19.92s），API 681b2f0 與 Render a425321 真 PostgreSQL/MinIO/CPU Render，RGB/RGBA、尾隨資料、兩 PG replica 權限、stage4、JSON deadline 均通過；無 OOM，已清理。Prompt API 7816fe2：23 focused +115 regression，本機單元通過，真上游合約未測；將實際 synthetic HTTP checker 與 PG/MinIO 端到端跑完才進 main。
- Frontend 獨立加固 2fcefdfa：49單元、既有10套 canonical Chrome、重分割/過期 scope/錯誤回執等新增情境。Prompt Check 同 GLB 合併候選進行完整回歸與實際後端聯測。
- 2GiB 實測 report：Render `docs/verification/render-2g-capacity-20261224.md`；1 GiB 舊與2 GiB 新結果不可解讀為速度線性提升。混合負載仍受 CPU 限制；不擴大面數預算。

最終依三倉確切 commit、全量不跳過、真實服務串接及遠程 CI 確認後更新，禁止把本機合成上游當成真實正式服務。

## 整合後實際驗收（2026-12-24）

以上重現之 P1/P2 修正均入整合候選；API `4dadbb5d`、Render `a425321` 完整強制驗收 **290/290**（178.66s，零失敗／錯誤／跳過）；Frontend `a1023801` 實際 Chromium 品質檢查與裁切、隱式範圍、遺失受理回應重放合計 34 次 POST。Render 另以精確版本驗證兩種 100 萬面＋4M unique／8M expanded 紋理模型，峰值 1,138.2MiB、來源／材質不變、無 OOM。本機 5 個隔離容器已清理。正式來源、SSO、資源與 FFprobe 原生隔離部署驗證仍不冒稱完成。詳見執行計畫與機器可讀整合證據。
