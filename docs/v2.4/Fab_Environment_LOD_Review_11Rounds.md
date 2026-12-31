# Fab 環境元件、場景容量與顯示 LOD：十一輪決議
2026-12-31｜設計＋隔離原生渲染試驗；正式部署容量尚未簽核

## 一頁決策

- 環境元件由管理員動態導入、分類、發布及邏輯刪除；復用公共 `robot_library_assets`，不進隊伍 `assets`。新增單一可信 `asset_type`（robot / fab_static，舊資料預設 robot）。分類/品牌維持資料庫可維護，不硬編碼地板、推車、貨架、柜子。環境件僅可調整組裝實例尺寸，公共原模型不得被覆蓋、裁切或透過用戶下載。Robot URDF 保持尺寸保護。
- 原始 GLB 永遠作為該 revision 的權威模型；對有實際收益的高複雜靜態 GLB，持久保存一個可選 `display_glb` descriptor（延續 manifest.extras），不是多個永久歷史檔。預生成目標先採 **100,000 面的軟目標**，不拒絕高於目標的合法原件；若品質不過門，嘗試更保守的 250,000 面或保留原檔。低面件不重複寫入。目標需實機壓測後定版；不是匯入限制。
- 普通顯示讀取已驗證的低面檔，不再每幀下載高模。精確量測、裁切、工程輸出只使用真正原檔。原始上傳與內容驗證維持完整。
- 場景顯示仍以既有 100 萬面預算為起點；場景容量不只依面數，還包含實例、頂點、材質/紋理、解碼記憶體、不同來源合計 bytes、URDF 關節及併發。
- 首版新 feature **48 件為壓測目標**，目前正式限制仍24。只有三倉契約與真實混合/併發驗收達標才調高。96 只是診斷對照，不建議直接上線。使用者不看到面數、bytes 或內部技術閾值；顯示物件數、已簡化預覽而原檔不變、具體「減少或暫時隔離模型」行動。
- 鋸齒：先修前端選中輪廓與 Canvas 取樣，輕場景試驗後端 1.25–1.5 倍抗鋸齒；不提高所有影格 wire resolution、不增加拖曳時 API 次數，精確拾取座標維持原圖。

## 11 個檢查點及證據
五位獨立評審分別檢查 API、併發、幾何、UI/UX 和 DB。此處是十一個設計/實驗檢查點，不冒稱十一輪完整公司端到端測試。運行證據包括公開原廠模型、合成幾何及本地 VTK 9.7.3 / EGL llvmpipe CPU；沒有正式集群新功能 SLA。

| 輪次 | 檢查 | 證據和修改決議 |
|---|---|---|
| 1 | 現行限制來源 | 24 是三倉工程保護，非性能推導；直接 scene.compute 25 個第 0.089ms 拒絕。64MiB 是每請求去重後不同源檔 bytes；不是儲存容量。 |
| 2 | 件數獨立成本 | 同源約30萬面，8/24/25/48/96 影格暖態中位數約100/94/78/88/77ms；不同源且包含 image/background/layer 的三層 PNG 為418/396/389/546/782ms。25未出現崖點，96成本較高。僅原生下層診斷。 |
| 3 | 初次降面收益 | Kassow KR810 靜態試驗 363316 面→249992（4.98MB）或99994（1.98MB）；100k輪廓IoU .99976，50k 觸發誤差保護。合成500k紋理模型降250k、100k、50k皆可，100k影格0.201s vs 250k 0.554s；Go2 靜態試驗約399k 連250k都無法安全達成。故軟目標100k、品質優先回退而非強制。 |
| 4 | 二次降面與精度 | KR810 250k→100k 1.18s，直接L0→100k 3.337s；相對原圖RGB MAE .91 vs .87。級聯會累積且失真無法只以當次輸入判斷。優先從L0按需重建更低cap，受限任務＋cache，不能每次drag重算。 |
| 5 | 混合原生關節 | Go2 398632面/42 links/12 joints。Go2×2+500k靜態機台，真實 display_scene 將靜態降至202736、兩隻仍保真合計1M；三隻單獨1,195,896已超保護下限。不要合併URDF關節變成靜態；未來需原生 per-link 顯示代理才可擴。 |
| 6 | 資產生命週期 | 原檔model、七圖、可選display_glb descriptor在現有manifest；sourceSHA/asset revision/algorithm/target/bounds/pivot/質量指標綁定。準備與提交分離，現有file_ops/CAS/精確GC；不佔Image/Text worker名額，不存多級永久 LOD。 |
| 7 | API與容量/UI | 場景候選先解析並權威驗證，成功才加入歷史。顯示代理明確標 approximate，消費者不把proxy triangle當原始資料。前端僅驗欄位與關係，不額外維護任意業務閾值。實際資源安全邊界仍由Render檢查。 |
| 8 | 3M/10M 預處理 | 500k同源×6合計3M，現行 cold 3.352秒，warm 0.36–0.40秒；預生成單源166666面后cold 0.401秒，檔案9.01MB→3.01MB。20例1,000萬原始目前直接拒絕；離線50k代理×20=1M顯示面，實際繪製0.277–0.309秒；只證明代理診斷可行，非精確支持10M。 |
| 9 | AA 真實圖片 | UR5e/TM30SFT真實公開模型＋另外一靜態物件，1000×700選中三層PNG；1× partial-alpha像素均0；1.25×分別207/252，1.5×344/400，2×465/632。暖態時間 UR5e 309/334/413/493ms；TM30SFT256/419/357/379ms（2樣本、雜訊明顯）。原始尺寸不變。現有MSAA=0、700k採樣預算使大視窗跳過SSAA；前端硬膨脹選中輪廓，低DPI local bitmap 放大。優先有界高品質前端與輕場景AA，尚需實際drag驗收。 |
| 10 | 併發與生產放寬 | 既有4 pod mixed benchmark 0.5RPS多次busy；新feature以各源/冷暖/低高面/多隊壓測，現階段不給正式吞吐SLA。 |
| 11 | 最終決議及異常回退 | 先確立100k軟目標、48件候選及現行1M實際顯示預算；按品質門與真實環境壓測調整。維持25件拒絕至新能力正式驗收，任何超限都不損原場景/原檔。 |

## 資料與讀取設計

示意（路徑實際使用現有工作區/公共庫asset key分配規則，不隨意增加新命名層級）：

```json
{
  "model": {"key": ".../model.glb", "sha256": "<original-file-hash>", "bytes": 9012724, "contentType": "model/gltf-binary"},
  "views": {"iso": {"key": ".../iso.png"}},
  "extras": [
    {
      "role": "display_glb",
      "key": ".../display.glb",
      "sha256": "<proxy-file-hash>",
      "bytes": 3012880,
      "contentType": "model/gltf-binary",
      "sourceSha256": "<original-file-hash>",
      "algorithmVersion": "<version>",
      "targetTriangles": 100000,
      "renderedTriangles": 99994
    }
  ]
}
```

完整原始bounds/單位/座標基準已有或由可信Render metadata補充；禁止瀏覽器宣告自己的originalTriangles、proxySHA或權限。原档 revision 主檔仍尊重「编辑覆盖即替换」既定策略：保存原匯入檔與因顯示需要產生的低面檔不能混淆；不增加通用歷史版本表。精確組裝依賴繼續固定原始源；代理不跨owner裸key引用，舊pin不被庫更新或邏輯刪除破壞。顯示代理缺失或舊版可重建，不能刪原檔或以代理冒充原檔。新owner內原檔與代理建構完後CAS，失敗清精確候選key。初次可以同步受限或優化CPU背景路徑，只有實驗證明需要持久任務才新增最小任務機制，絕不放入既有Image/Text generation queue。

## 場景載入與動態降面

1. Workbench 驗證權限、asset revision/pin、可信 geometry stats；先進行資源預算，不讀完整高模集合。
2. 計算可見 occurrence 次數；重複source只讀一次文件但每occurrence計算 geometry。先保留URDF及不能安全降面的幾何、小模型；從100萬顯示預算扣除保留成本。
3. 靜態來源選符合一次預生成LOD的原檔或代理。預算不足時沿用現有salience/重複權重分配；必要時只對需要的來源從原檔生成更低cap（受限CPU，來源＋cap＋algorithm/cache key去重）。不要隨相機或旋轉每影格重算，僅場景組成/明顯尺寸改變再分配，保持平滑。
4. 渲染候選圖成功才提交新增；若LOD質量保護失敗或原生下限超出，保留已顯示場景、選中及undo，清楚提示隔離/減少物件。精確操作不可使用顯示代理。
5. 允許儲存合法可瀏覽的組裝描述及依賴；若精確合併GLB超預算，清楚區分可儲存與精確導出不可用，以現有可選derived策略，不損模型。

## 上線驗收
- 實際公開GLB/URDF、Fab多孔高架地板/推車/柜子/貨架，低面與高面、透明與帶紋理、不同數量/相同源與不同源、原始百萬/三百萬/千萬面診斷。8/24/25/48/96個；將48作候選，對 1/2/4 Pod、0.25/0.5/1 RPS持續與過載峰值/soak實測。
- 逐次記錄 cold/warm、端到端P50/P95、CPU core-s、RSS/cgroup/OOM、503、Render實際讀取與降面次數及 bytes、源SHA不變、低面圖七視角與原點上下限。測容量不僅靠面數，更要真實關節與紋理。
- 散併發重建、源替換、GC、舊pin、權限、唯讀、未發布、管理端新類別/新元件上傳、尺寸實例修改與存檔/重開/撤銷。使用者界面僅一般語言容量提示。
- AA：真實廠商機械臂選中前/選中後、拖曳中、鬆手，DPR1/1.25/2、窗口尺寸變化、重複操作、遮擋/拾取與精確量測同一像素相機；不可新增每拖動一幀 API。
- 原fix全量CI通過與合併後，另開 `feature/fab-environment-lod-20261231`，由三倉共同基線啟動，先設計及實驗，再確定實施、壓測和正式上限。未通過真實聯合驗收不合main。公司服務/Windows不操作。


### 48-instance 候選實作

在隔離私有 ASGI、CPU Render、原始近 100 萬面的 48 件混合場景已完成候選測試（1.85s、峰值 RSS 804MiB、受控 503 後恢復，49 件被明確拒絕；Render commit ed6f9b06）。本候選把 API/Render 契約統一為 48 實例及最多 48 distinct multipart model parts，access/context 返 editorLimits；不修改獨立 bytes、geometry、texture 保護。這是隔離環境證據，正式公司多 Pod 與 provider 尚未簽核，必須同版部署三倉、先全數更新 Render Pod 再更新 API/Worker/FE；回滾須考慮既存 48 件組裝與新代理附件格式。


雙進程補充驗收：兩個隔離 Render 進程、各 1 in-flight，獨立 2 CPU 上兩個 48 件並發請求約 2.39 / 2.42 s，額外 4 個過載請求立即收到 503、Retry-After 1，恢復後約 1.21 / 1.23 s；共享 1 CPU 約 4.46 / 4.48 s，恢復 2.56 / 2.59 s。6 次 200 圖的 SHA 一致；兩進程總峰值 RSS 1238.5 MiB。建議每 Render Pod 獨立 1 CPU、僅 1 個 in-flight；測試是隔離本地進程，不是公司真實 K8s 或 SLA，不據此提高其他資源上限。

完整 Workbench API 本機回歸（隔離 PG + SeaweedFS S3 相容服務 + 指定 VTK Render 候選）：54 項通過（36.79 s），包含原有模型、權限、精確/LOD 路徑、Fab 上傳發布、48 件 frame/save/open、49 拒絕、已刪除共享源仍可讀已保存 pin、錯誤 pin 拒絕。另以四款原創靜態 Fab GLB（12 地板＋12 推車＋12 貨架＋12 柜子）進行完整 admin 上傳發布與組裝驗收：1 項通過（10.00 s），48 件首次 API frame 319.7 ms、保存重開 API frame 452.2 ms；四個 distinct pinned source 各只下載一次，重開與原圖 SHA256 完全相同（0ab014d98e1b505dfb64807dd8aab5542552a7bcb43df83f6e7439661ce53e74）。本地 MinIO 二進位受 netlink 沙箱限制，這些是實際 S3 相容服務而非 MinIO 原生實測；聯合 GitHub CI 仍要求 MinIO，真實公司服務及 K8s 尚未驗收。