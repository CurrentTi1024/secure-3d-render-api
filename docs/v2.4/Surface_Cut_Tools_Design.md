# Robotic Workshop｜視覺裁切工具：設計與驗證
> 2026-12-25｜獨立 Feature 設計稿，**未合併 main、未開放 PROD**。實驗使用非敏感合成 GLB。

## 1. 使用者只需要三個動作

| 步驟 | 操作 | 行為 |
|---|---|---|
| 01 框選 | 矩形、橢圓／正圓、多邊形套索 | 正視圖直接選取，矩形／橢圓可拉伸、移動；Shift 或觸控「鎖定正圓」；套索逐點、撤銷、閉合 |
| 02 預覽 | 深度滑桿（由外往內）；明確「穿透」 | 透過原始正視圖及側面深度示意確認範圍；在等角／六向結果比較前後。拖曳只在 Canvas/SVG 畫選取框，不逐幀 HTTP 渲染 |
| 03 儲存 | 確認並儲存 | 明確提示覆蓋模型；預覽過期、選取改變、版本變更、失敗或權限不足皆禁止確認 |

進階精確設定使用 mm，而不是強迫輸入六個 XYZ 座標。模型編輯只開放已儲存且符合規則的 workspace SINGLE GLB（上傳或成功生成），原生 URDF、Robot Library、已發佈、組裝及不合格資產不開放。保留既有七向查看，瀏覽器永遠只接收 PNG，不傳原始模型。

## 2. 關鍵技術鏈路
```mermaid
flowchart LR
    U["選取形狀<br/>拖曳／套索＋深度"] --> F["React + SVG／Canvas<br/>標準化 2D 選取"]
    F --> A["Workshop API<br/>隊伍、資產 revision"]
    A --> S["MinIO 私有 GLB<br/>完整性驗證"]
    S --> R["Render：VTK orthographic<br/>正視 PNG + 投影參數"]
    R --> F
    F --> P["預覽 API<br/>selection + projectionId"]
    P --> G["CPU 幾何子程序<br/>2D → 3D prism<br/>候選三角面過濾＋裁切"]
    G --> E["GLB writer<br/>UV／NORMAL／材質保留<br/>重載驗證"]
    E --> R2["VTK 同相機<br/>裁切前後 PNG"]
    R2 --> F
    P --> I["PG ephemeral intent<br/>recipe + source/derived SHA"]
    F --> C["確認儲存<br/>previewId + requestId"]
    C --> I
    I --> E
    E --> W["MinIO 覆蓋候選＋7圖<br/>PG CAS 提交"]
```

### 真實影像如何精確對應三維位置

現有 renderer 使用 VTK 平行投影：`span` 是垂直可視範圍（公尺）；影像長寬 W/H。UI 對實際顯示影像計算標準化座標 u,v∈[0,1]（排除 CSS letterbox；Y 由上至下）。令 C 為模型 authored 座標的相機中心、R/U 為相機向右／向上單位向量：

`P(u,v) = C + R·(u−0.5)·span·W/H + U·(0.5−v)·span`

N=R×U 朝相機。從模型最靠外的平面往 −N 延伸指定深度，建立裁切區域；在前緣加極小容差納入外皮，只有「穿透」才延至背面外側。**不是拿 PNG 外框直接乘模型尺寸猜座標**。現有 GLB reader 會將模型對齊底面中心，必須補回同一 authored anchor 才能裁切原檔。

實際 VTK 9.7.2：3 個不同位移／尺寸的 GLB × 3 個視窗比例 × 6 正視方向 × 4 點 = **216** 次 WorldToDisplay 往返驗證；最大數值誤差約 1.14×10⁻¹³ px、4.97×10⁻¹³ mm。這是公式與 VTK 的浮點一致性，不代表使用者操作有奈米精度；實際精度受圖像像素、滑鼠選取及源模型品質限制。

### 形狀與裁切算法

- 矩形：4 條邊＋前後平面，沿正視方向形成矩形柱。
- 圓形／橢圓：像素比例校正後的橢圓，多邊形逼近；64 邊的面積誤差約 0.16056%，可依弦高 tolerance 選擇分段，超過算力限制拒絕或明確提示。
- 不規則套索：驗證簡單多邊形（不自交、無重複／退化點），凹多邊形用 ear clipping 拆成凸區域；內部分割邊採一致容差，避免漏切。
- 以 AABB 篩選候選面，向量化半空間測試。完全外側保留、完全內側移除；只對邊界相交面切割，使用重心係數插值位置、UV、法向、頂點顏色，重建三角面。保留 GLB 材質貼圖與原模型座標。
- **表面裁切不生成孔壁、底面，也不一定得到封閉實體**。布林實體挖空另列受控功能，只有封閉且符合拓撲條件、驗證材質及結果後才可開放。

## 3. API 草案（沿用 V2.4）
所有公開接口 POST `/api/workbench/v1/editor/{function}`、code/message/data。既有 capability / cancel / apply 不增加必須欄位；保留既有矩形 V1 regression，正式新 UI 使用 surface-prism-v2。預設功能關閉，正式合併前驗證。無新增 PG 表。

| Interface | Request / data | 目的 |
|---|---|---|
| surface-cut-capability | assetId + expectedRevision | 判斷原模型是否有權且符合裁切規則 |
| surface-cut-source（新增） | assetId, expectedRevision, view → PNG, projectionId, raster W/H, C/R/U, spanM, bounds, depthMaxMm | 取得指定實際正視圖與精確 frame；不變更資產 |
| surface-cut-preview | assetId, expectedRevision, selectionView, projectionId, selection, depthMm, through, view | 用正視座標重算，輸出同 review view 的前後 PNG + previewId |
| surface-cut-cancel | assetId, expectedRevision, previewId | 取消臨時預覽 |
| surface-cut-apply | assetId, expectedRevision, previewId, requestId | 同 recipe 重新驗證，原子覆蓋，七向預覽更新 |

Selection schema 示意：
```json
{"shape":"rectangle","bbox":[0.25,0.30,0.65,0.70]}
{"shape":"ellipse","bbox":[0.25,0.30,0.65,0.70]}
{"shape":"polygon","points":[[0.25,0.30],[0.65,0.30],[0.65,0.48],[0.48,0.48],[0.48,0.70],[0.25,0.70]]}
```
獨立 shape 欄位由 schema 嚴格識別。BBox 與節點均採實際 raster 的歸一化座標，深度由外向內，以 mm 表示。在 Render 以原始 model hash、視角、固定 camera frame 版本重建投影並核對 projectionId；不信任 client camera matrix。既有 PG surface_cut_intents.recipe JSON 原樣記錄新 recipe，apply 以既有 revision、source/derived SHA、TTL、scope、idempotency fence 防止錯誤覆蓋。

## 4. 實驗結果（真實 GLB 重新載入與 VTK）
Windows host 算法＋GLB writer，**不包含 HTTP／PG／MinIO 或 native CPU 限額**。以下 250,000 三角面不等於 250,000 點，也不是百萬面的性能結論。

| 形狀 | 原始 250,000 triangles → 輸出 | 運算時間（秒） |
|---|---:|---:|
| 矩形 | 232,768 | 0.373 |
| 正圓（64 邊） | 234,786 | 0.865 |
| 橢圓（64 邊） | 235,738 | 0.836 |
| L 型凹多邊形（6 點） | 233,641 | 0.561 |

24 次 derive 實驗（400、99,856、250,000 triangles 與實際合成機台）均通過，GLB 原貼圖與材質 SHA 保留；8 個小型重複 recipe 產生 byte-identical GLB。合成機台測前門、內部層及背板，淺切和穿透真正 PNG 結果見附圖。低面數模型複雜裁切可能**增加**三角面（例如原 400 面橢圓穿透變 1,304 面）；這是邊界重新三角化，而不是降面。切掉原包圍盒外緣可能改變模型底面 anchor；實測偏移 0.099999994m，現有 API 會拒絕 >1e-8m 的 anchor shift；不能讓已組裝物件突然位移。

## 5. 生產放行條件
1. 三倉獨立分支，不改 main；新功能仍 default off。
2. 6 方向真實 PNG 投影、前端 DPR／letterbox／縮放／触控、拖曳、鍵盤、過期 receipt、舊請求不得保存。
3. 嚴格驗證：自交、退化、過短邊、無相交、全刪、貼圖、共享 mesh、不同變換、惡意資料和跨隊權限；source revision/head 變更時拒絕覆蓋。
4. 對 25萬／50萬點的 GLB 測實際面數，另以 50萬、100萬面、多材質和邊界密集資料在 1 CPU/2 GiB 的既有 native 限額下實測。先以 64 輪廓邊、25,000 boundary candidates、每面 fragments≤256、總輸出≤1M triangles、GLB≤32 MiB 保守隔離；量測後調整 aggregate edge-plane 工作預算，不能只看平均 case。
5. 真實 API + PostgreSQL + MinIO + Render + Chromium端到端，確認預覽不改檔、取消不改檔、覆蓋時七圖一致、舊 assembly pins 不變、並發與失敗不殘留。最終 feature 分支 CI 全綠才能提出合併。
6. 實體挖空是獨立下一階段；對有破面、非流形、自交、未封閉資料不可默默修復或假成功。

## 6. V2 feature 本機整合驗收（2026-12-25）

**此段為歷史驗收（當時預設關閉，未合併 main）。** 2026-12-29 起現行契約預設啟用、需 Render ≥2GiB bounded cgroup 及單 native admission；詳見 surface-cut-feature-contract.md。 固定 runtime：Render `d0718e3`、API `2ef26c9`、Frontend `0e13f26`（後續僅測試和文件追加）。
- Render 310/310 本機測試；Linux 1 CPU / 2 GiB 12 個實際 HTTP source→preview→derive +7 邊界拒絕／anchor 檢查。498,436 triangles 的矩形／橢圓／凹套索預覽 2.639/2.817/2.676s；1,000,000 triangles 3.967/4.090/4.096s，derive 2.173/2.569/2.383s、來源 SHA 不變、衍生 bytes 可重現、材質貼圖保留，1,007,333,376 B cgroup peak、無 OOM。不得以此單服務合成壓測推論公司 SLA。
- API 407/407 完整 PG、MinIO、Linux VTK release gate，164.50s，0 failure/error/skip。額外 V2 真實驗收 35.65s、全部六向精確投影在±3px內；21 負面場景、矩形/橢圓/L 型儲存、7 張 PNG hash、revision 及舊 assembly pins；橢圓面積差約 0.84%（使用適應性弦高 tolerance），屬有界近似。
- Frontend 61/61、TypeScript/Vite、18 語系真實 Chromium Mock 回歸；真實組員瀏覽器 36 POST，矩形、橢圓、正圓、L 型套索皆通過，實際儲存並重開七張 512×360 PNG、revision1→2、無 JavaScript 錯誤、無原始模型下載、無直接訪問 Render。桌面 footer 修正；觸控為 Chromium 模擬，未使用實體手機。
- 另發現 main 既有委派 Admin 平行查詢可能回 503；一般隊員同條件並發正常。該問題由獨立 main-based bugfix 處理，不放寬安全 gate、不混入裁切分支；因此不宣稱正式 PROD 或全部角色已放行。
- 正式 Fab corpus、公司端點、IAM/TLS/SSO、目標 K8s、安全隔離、實體挖空和長時間負載仍待驗證。新 V2 feature 分支僅供測試整合，不修改 main。

機器驗證證據：`Surface_Prism_V2_API_Evidence_20261225.json`、`Surface_Prism_V2_Browser_Evidence_20261225.json`。
