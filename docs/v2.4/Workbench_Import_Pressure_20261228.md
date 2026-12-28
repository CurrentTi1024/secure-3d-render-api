# Workbench GLB / URDF 匯入相容性與壓力測試

測試日期：2026-12-28。**實測是雲端一次完整壓力測試，不是公司正式環境容量保證。**
API 為當時已整合 0014 精簡 PG schema 的本地 Workbench 日期分支工作樹（95ae761 後的在地清理；非已發佈 commit），Render 為已修正 optional glTF material extension 的 VTK EGL/Mesa llvmpipe 工作樹。因執行環境重連重置暫存目錄，第一次完整測試原始 JSON 已遺失；以下數值由當時完整工具輸出與即時結果記錄重建，非補測或推估。第一次單 CPU affinity 嘗試中斷，環境恢復後已針對確切 API commit c5e4a91 完成第二輪單核心 affinity 測試（見第六節）；仍無正式 4 Pods 或 K8s CPU quota 實測結論。

## 測試環境及方法

- 實際 Uvicorn Workbench API HTTP multipart：`POST /api/workbench/v1/asset/import`（隊員）、`POST /api/workbench/v1/library/upload`（管理員）。
- 實際 PostgreSQL 16.2 臨時 DB，Alembic 0014；實際 Render VTK 9.7.3，EGL llvmpipe CPU，LP_NUM_THREADS=1、VTK_SMP_MAX_THREADS=1。主機允許 9 邏輯 CPU，數值未經 CPU quota 限制；底層運算仍可多執行緒。
- AWS S3 HTTP 協議以 Moto emulator 實作，實際由 Boto3 存取；**非 MinIO 原生**。測試使用獨立臨時資料庫、bucket、synthetic auth；不存取公司電腦、公司資料或正式服務。
- 以合成靜態 GLB、3-link/2-joint URDF、ZIP、7z；原始 bytes SHA256、檔案 manifest、實際私有 Render；各類檔案通過 API 實際存取。32 MiB + 1 byte 測試。合成 grid 以 2n² faces 輸出 GLB。
- 並發：每組 1/2/4/8 個同時送出，分為同隊伍及跨兩隊伍＋admin，GLB 與 ZIP 混合。每組只跑一次，P95 是 nearest-rank 的樣本最大值；不等於穩態 p95。成功 RPS = 成功筆數 / 該組牆鐘耗時；未把 503 計作成功吞吐。CPU/RSS 每 100 ms 取樣 API 及 Render 程序樹，包含常駐庫、mesh、frame、快取，不是整台機器記憶體，peak 可能低估短瞬間。

## 一、格式與防護 — 32/32 與預期相符

兩個入口，各 16 個測試，合計 32 個，7 個有效類型成功、8 個資料類錯誤 422、1 個超過 32 MiB 上限遭拒，兩個入口一致。

| 類型 | 實測結論 |
|---|---|
| 普通靜態 GLB，檔名大寫 .GLB、一般 MIME hint | 成功 |
| 含 KHR_materials_specular optional extension、有 core PBR fallback 的 GLB | 成功 |
| 單獨 primitive URDF，3 links、revolute 和 prismatic joints | 成功 |
| ZIP：大寫 .URDF 與 .GLB visual，STL collision，package:// 本地相對依賴 | 成功 |
| 7z：同樣的 mixed visual/collision | 成功 |
| ZIP：STL visual | 成功 |
| ZIP：DAE visual、大寫副檔名 | 成功 |
| KHR_materials_specular required | 422 |
| GLB 外部 URL resource | 422 |
| GLB 截斷／長度不符 | 422 |
| ZIP path traversal | 422 |
| URDF 依賴缺失 | 422 |
| URDF 外部 URL mesh URI | 422 |
| ZIP 截斷 | 422 |
| 使用 .GLB 名稱的非模型 bytes | 422 |
| 32 MiB + 1 byte | 拒絕（413） |

有效小型模型：隊員約 0.49–1.03 秒；管理員約 0.64–1.20 秒；無效模型通常約 0.01–0.13 秒（body 上限另計）。這次 optional GLB 具有 PBR fallback，**無法從此輪數據單獨宣稱大尺寸真實 texture 模型的性能**；Render 另外已有含 texture + vertex color 的功能回歸，但第二輪已於環境恢復後增加小型 texture fixture（見第六節）。

## 二、同時匯入吞吐及延遲（單 API＋單 Render）

| 並發 | 範圍 | 成功／503 | P50 s | P95 s | 成功 RPS | API peak RSS MiB | Render peak RSS MiB |
|---:|---|---:|---:|---:|---:|---:|---:|
| 1 | 同隊伍 | 1/0 | 0.8015 | 0.8015 | 1.241 | 148.94 | 441.96 |
| 1 | 跨隊＋admin | 1/0 | 0.6845 | 0.6845 | 1.456 | 148.93 | 454.64 |
| 2 | 同隊伍 | 1/1 | 0.3329 | 0.5542 | 1.773 | 148.99 | 454.66 |
| 2 | 跨隊＋admin | 1/1 | 0.4957 | 0.8657 | 1.145 | 149.01 | 454.67 |
| 4 | 同隊伍 | 1/3 | 0.2229 | 0.6380 | 1.552 | 150.09 | 454.67 |
| 4 | 跨隊＋admin | 1/3 | 0.2171 | 0.7869 | 1.241 | 150.18 | 454.67 |
| 8 | 同隊伍 | 1/7 | 0.3544 | 0.9625 | 1.019 | 150.31 | 454.70 |
| 8 | 跨隊＋admin | 1/7 | 0.2138 | 0.7065 | 1.392 | 150.38 | 454.72 |

**瓶頸證據：** 私有 Render 日誌實際 `/api/render/v1/urdf` 和 `/preview-views` 回 503；API 保留 `Rendering capacity is busy.`。不是 PG connection error，也不等於匯入相容性 422。這是現有 Render 單程序 admission/backpressure。拒絕請求也包含在 P50/P95 中，因此不能把整體 P50 誤認為成功匯入速度。8 concurrent 測試非壓垮系統，故障受控；應由 UI 顯示忙碌、讓使用者新操作重試，避免同步重送熱循環。多 pod 分流、連續到達、同時大模型未正式壓測。

## 三、GLB 面數、體積及 CPU/RSS

本輪單模型上限策略：互動 display source 支援至 1,500,000 faces；精確渲染及 surface cut 的獨立保護上限仍需按照 Render 規格，不可混稱。

| 面數 | GLB bytes | 結果 | 耗時 s | API peak RSS MiB | Render peak RSS MiB | Render CPU seconds | Render 平均 cores | Render sampled peak cores |
|---:|---:|---|---:|---:|---:|---:|---:|---:|
| 101,250 | 1,828,688 | 成功 | 1.6260 | 155.46 | 462.25 | 0.88 | 0.540 | 1.090 |
| 500,000 | 9,012,792 | 成功 | 4.5144 | 163.05 | 545.53 | 5.44 | 1.203 | 7.027 |
| 999,698 | 18,012,328 | 成功 | 5.8117 | 194.01 | 805.13 | 6.70 | 1.150 | 7.396 |
| 1,506,848 | 27,144,888 | 422 | 1.2048 | 216.12 | 736.55 | 0.22 | 0.179 | 0.899 |

- 單程序較低面數常駐 Render RSS 約 424–455 MiB；近百萬面峰值 805 MiB。1.5M 超限案例的較高 baseline RSS 受前一成功案例快取／記憶體保留影響，不能視為超限資料完整解碼的 memory cost。
- 500k / 1M 面資料平均 CPU 高於一核心，瞬間多核工作。這些 latency 不可直接套用 1 CPU limit；單 CPU affinity 後續補測見第六節。預設給 2 GiB Render 容量可作保守測試起點，不是上線 SLA 或 OOM 保證。
- 合成 grid 不代表所有廠商 URDF 或機台 GLB；真實材質、貼圖、mesh 數、關節、表面拓撲與場景多模型合計需另外驗證。壓測沒有掃過所有 1.5M 以下模型。
- 不應直接上調場景 face ceiling 或擅自全部降面；需以近 1M 模型多物件組裝、1 CPU/2 GiB 配置和 CPU throttling 實測選擇 proxy/降面策略。

## 四、冪等、部分寫入及資料完整性

- 同一 request UUID 四筆同時匯入：1 成功（0.6351 秒），3 筆 409 in progress（0.0456–0.0570 秒）；再次相同 request 回相同 asset/revision（0.0433 秒），相同 UUID 不同 payload 409（0.107 秒），PG 只有 1 份對應資產。
- 故障注入：在實際 S3 寫入物件和前兩張預覽後，指定 candidate 的 left preview PUT 人為拋 OSError；API 503 `Object storage is temporarily unavailable.`（0.6028 秒），file_ops failed；已登記精確 key 4 個，實際存在 3 個，全部被 cleanup_keys 登記，無半成品 manifest。
- 所有本輪資料列：隊伍資產 42，Library 20；已就緒隊伍 18、Library 8；其餘為有意拒絕／忙碌／故障產生的終止狀態。所有 ready manifest 均含 7 視角，所有 manifest 指標實際 S3 HEAD 長度符合；half manifests 0、writing ops 0、failed ops 36。未將終止失敗列算為成功。
- 另一次最新 PG archive E2E 已通過 dimension/joint 覆蓋、nested immutable pins、普通成員軟刪除、每日 GC 保留所有邏輯刪除資產及只清理退休 keys。第二輪 duplicate save、texture fixture、paced-arrival 已完成（見第六節）；較重真實貼圖仍不在範圍。

## 五、剩餘正式驗收

1. 已完成恢復後完整整合版 API c5e4a91 重跑及 raw JSON 保存；其他後續 commit 需重新跑受影響測試。
2. 已完成 Render 單 CPU affinity；仍須 K8s CPU quota、1/2 GiB memory limit、多模型組裝及 2/4 Render 副本負載分流。
3. 實際 native MinIO（非 Moto）及公司相容性驗收，原始 UR5.zip 與特殊 GLB 仍需取得樣本。
4. 小型 texture GLB、同一 request 併發保存和 0.9 秒間隔 paced-arrival 已完成；尚需大貼圖和真實廠商重資料。


## 六、恢復環境後的第二輪：單 CPU affinity 實測（完整 JSON）

**測試 API commit：** `c5e4a91c6f3899d90be5b102792c1c32c608a3f3`（獨立持久 snapshot）；Render 當時本地 commit `c2dde6cc96814001080f8076fd42b71ac6c6db79`。Render 原生 VTK 9.7.3/EGL llvmpipe，`taskset -c 0`，實際 `cpu_affinity=[0]`。API 與其他 fixture 服務不限制 core，沒有 cgroup memory limit，也沒有模擬 K8s throttling。S3 為 Moto HTTP，原生 MinIO 尚需驗收。原始數據 `results-onecore-c5e4a91.json`，測試工具 `workbench_import_pressure.py`。

### 格式驗收：36/36

隊員和管理員入口各新增實際 128×128 checker texture + vertex color + optional KHR_materials_specular GLB，及將其引用為 URDF Visual GLB 的 ZIP（Collision STL）。全部 18 項/入口的預期結果均通過，合計 36/36（每入口 9 成功、8 個 422、1 個 413）。小型 texture 數據：

| 入口 | 模型 | 耗時秒 | API peak RSS MiB | Render peak RSS MiB |
|---|---|---:|---:|---:|
| 我的模型 | Texture GLB | 0.6838 | 182.66 | 406.97 |
| 我的模型 | Texture GLB visual + STL collision ZIP | 0.5408 | 182.71 | 407.01 |
| Robot Library | Texture GLB | 1.1830 | 185.78 | 462.37 |
| Robot Library | Texture GLB visual + STL collision ZIP | 1.1598 | 185.79 | 462.41 |

### 單 CPU Render 的 burst 與 paced 到達

| 同時送出 | 範圍 | 成功／503 | P50 s | P95 s | 成功 RPS | API peak RSS MiB | Render peak RSS MiB |
|---:|---|---|---:|---:|---:|---:|---:|
| 1 | 同隊伍 | 1/0 | 0.9179 | 0.9179 | 1.071 | 186.10 | 462.44 |
| 1 | 跨隊＋admin | 1/0 | 1.2858 | 1.2858 | 0.773 | 186.13 | 477.61 |
| 2 | 同隊伍 | 1/1 | 0.4562 | 0.7682 | 1.289 | 186.31 | 455.59 |
| 2 | 跨隊＋admin | 1/1 | 0.4839 | 0.7825 | 1.267 | 186.37 | 455.59 |
| 4 | 同隊伍 | 1/3 | 0.2396 | 0.8907 | 1.108 | 186.55 | 455.59 |
| 4 | 跨隊＋admin | 1/3 | 0.2407 | 0.7523 | 1.306 | 186.62 | 433.80 |
| 8 | 同隊伍 | 3/5 | 0.6578 | 1.5173 | 1.947 | 187.65 | 433.82 |
| 8 | 跨隊＋admin | 2/6 | 0.3992 | 1.2352 | 1.592 | 187.67 | 433.84 |

所有拒絕仍為 Render 503 `Rendering capacity is busy.`。更多成功筆數來自 multipart及 PG 進入時間差，不是 Render 單 process 開啟了更多 native concurrent slots。固定每 0.9s 送一個小 GLB，兩隊伍交替，共 8 筆：**8/8 成功**，單筆耗時 0.4726–0.8766s，API peak 187.72 MiB，Render peak 433.85 MiB；未量測穩態持續 RPS，不以短樣本外推。1/2/4/8 同時 burst 仍有明顯 backpressure。

### 單 CPU Render dense GLB

| 面數 | GLB bytes | 結果 | 耗時秒 | API peak RSS MiB | Render peak RSS MiB | Render CPU seconds | 平均 cores |
|---:|---:|---|---:|---:|---:|---:|---:|
| 101,250 | 1,828,688 | 成功 | 1.2989 | 192.75 | 447.84 | 0.80 | 0.612 |
| 500,000 | 9,012,792 | 成功 | 3.8286 | 206.50 | 603.95 | 2.75 | 0.715 |
| 999,698 | 18,012,328 | 成功 | 5.3053 | 220.37 | 731.73 | 3.78 | 0.710 |
| 1,506,848 | 27,144,888 | 422 | 1.1510 | 267.27 | 740.45 | 0.38 | 0.317 |

取樣極短時間 peak cores 約 1.09–1.19，CPU 計數 tick/時間窗誤差可能略大於 1；實際 affinity 僅 CPU0。兩輪程式/依賴環境不同，不可以用兩次單樣本判定限制單核比多核更快。此輪近百萬面 Render RSS 732 MiB，API 220 MiB；不包括原生 MinIO、PG、kernel、Pod sidecar。可以先以 Render 2 GiB 記憶體作實際 K8s 壓測配置，API 至少需覆蓋近 267 MiB 觀測峰值和並發上傳餘量。仍不保證 1 GiB 可滿足多模型組裝或大量材質。

### 冪等及故障驗收

- 重複匯入相同 request UUID：4 併發 → 1 成功 rev0，3 個 409；相同 request 重播成功同 asset；同 UUID 異內容 409；PG 僅一個對應目標。
- 重複保存相同 request UUID：4 併發 → 1 成功 rev0→rev1，3 個 409；回應遺失後相同 request 重播仍 rev1；新 request 帶舊 revision 得 409，禁止舊 writer 覆蓋。
- 指定候選 left preview PUT 故障：503，0.4772 秒；file_ops failed，4 個已登記 keys、3 個實際物件，所有實際物件均已登記。
- PG 資產 52、Library 22；31 個 saved、10 個 Library ready；其餘為受控失敗或拒絕。**half manifests 0、writing ops 0、failed ops 33**。所有已就緒 manifest 包含 7 張真實預覽且 S3 HEAD 長度一致。

**建議：** Render 單程序擴容而非取消保護上限；將短暫 503 作明確、可重試 UI 狀態。模型上傳寫入已失敗時，新一次明確重試應使用新 request UUID，避免相同 request 409；成功結果重送則必須沿用同 UUID。多實例、持續到達、單 CPU K8s quota 和 2 GiB 真實 memory limit、較重 texture 與多模型裝配仍待上線容量驗收。


## 12/28 擴充 GLB 和 viewport follow-up

Render `cee5978b33b3bc0e487ff57638d1a73fa3ad375e` / Frontend `84a444ce798c8b7ce63ea7fc7e4d306531aca0ad`；新分支 `fix/workbench-20261228`。原生 Render 361/361 passed；API 71/71 regression passed；前端 78 unit 及 Chromium editor E2E passed。Khronos 7 真實 GLB 的 HTTP preview-views 49/49 PNG 非空，涵蓋 optional sheen/texture material fallback 與獨立實際 Draco/Meshopt/WebP/UV fixture。公司原檔與正式 K8s 驗收未完成，不冒充已驗證；PG/MinIO 全鏈路需要協調 CI。
