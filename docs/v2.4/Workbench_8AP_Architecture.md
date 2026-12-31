# Robotic 3D Workbench — 8 AP 架構與技術重點

**2026-12-30｜V2.4 callback 模式，現行分支源碼核對；10 表 / 134 欄 PG 設計（0025；0023 八個 Job policy 欄位、0025 一個任務邏輯刪除欄）。**
12/30 凌晨已驗證的 main 基線（不代表後續最新提交）：API `60c0bb1`、Render `63a29ea`、FE `699aa0b`。2026-12-29 已修訂 Image2CAD V2.4 無狀態影片交互（五條公開 A，私網 execute 不變）；Text2CAD 契約保持不變，正式 callback mode 必須完成雙方切換驗收。8 AP 含 OAuth2 Proxy；PG、MinIO、SSO 為基礎設施或既有外部系統，非 AP 計數。AP 表示邏輯服務；現行 K8s 範例將 Workbench API、Image Worker、Text Worker 放在同一 Deployment 的三個容器（每 Pod 一組），Compose 則為獨立服務。前端靜態伺服器可用 Nginx 基底，但不另建 Nginx 反向代理 Pod。

## 核心痛點及設計

| 痛點 | 核心機制 | 結論 |
|---|---|---|
| 原始幾何不可暴露 | 私有 MinIO + Backend 讀檔 + Render CPU offscreen + Canvas 2D PNG | 瀏覽器不取得原始 GLB／URDF |
| AI 生成耗時、Pod 動態變化 | Worker PG 原子占額、claim epoch、異步 callback、例外對帳 | 不長掛生成 HTTP；Image 每 Pod 一任務，Text 按實際 API key 容量；平台名額到固定截止及寬限後兜底釋放 |
| 多人共用隊伍與多檔保存 | 10 表／134 欄 ERD，team_assets、revision CAS、候選→原子 pointer swap | 無半套檔案；資產邏輯刪除不 purge，GC 僅回收未採納或退休中間檔 |
| 場景面數及載入相容性 | URDF 原生 FK、靜態 GLB LOD、有限解壓與 mesh 解碼 | 原模型保留，顯示按場景預算；拒絕無法安全載入的格式 |

**Worker 與 Provider 的終止邊界：** Provider 強制邊界（需雙方實機驗收）：取得 claim grant 前先原子預留真實容量，容量不足回明確未受理 BUSY；只有 grant ACK 才啟動一次。自 grant 後使用單調時鐘執行同一配置期限（Image/Video 600s；Text 1800s）。到截止立即取消可取消的計算、禁止新的推理／LLM 呼叫及後續模型或預覽寫入；無法硬中止的 GPU kernel／外部 API 呼叫仍佔用實體容量直至實際停止，繼續拒絕超量請求，不冒發 delivering／權威 failed。確認計算與寫入不再進行後，依既有 callback/receipt 發 failed（GENERATION_TIMEOUT）；若平台已終止，此回呼只按遲到回呼規則處理，不得翻轉狀態。不得自行重跑已授權的 executionId。Workbench 的邏輯 permit 與 Provider 真實容量是不同層；60 秒後僅由平台有限對帳兜底，不保證遠端硬終止，不新增 wire 欄位。

參見 [Image2CAD 時序圖與契約](Image2CAD_API_v2.4.md) 和 [Text2CAD 時序圖與契約](Text2CAD_API_v2.4.md)，兩者均禁止已授權執行的自動重派。

## Mermaid 8 AP

```mermaid
flowchart TB
    U[使用者瀏覽器] -->|同源 Cookie / HTTPS| O[01 OAuth2 Proxy]
    S[公司官網 / SSO] <-->|登入 / 官方身分| O
    O -->|預設 / 靜態頁面| F[02 Workbench Web React + Axios]
    O -->|核准公開工作台 POST| B[03 Workbench Backend]
    O -->|A-only：image / video| I[07 Image2CAD Service]
    subgraph WORKBENCH[Workbench 私網]
      B
      WI[04 Image Worker]
      WT[05 Text Worker]
      R[06 Render Service]
    end
    subgraph PROVIDER[生成服務]
      I
      T[08 Text2CAD Service]
    end
    P[(PostgreSQL)]
    M[(MinIO 私有 object storage)]
    B <-->|任務、隊伍、模型、配置| P
    WI <-->|領取、全域／Image quota| P
    WT <-->|領取、全域／Text quota| P
    B <-->|輸入、驗證、保存、預覽| M
    B -->|B2 prompt-check 同步| T
    WI -->|B execute 短 ACK| I
    WT -->|B execute 短 ACK| T
    I -.->|D claim / callback| B
    T -.->|D claim / callback| B
    I <-->|讀媒體與 selection、寫 GLB＋7 PNG＋receipt| M
    T -->|寫 URDF ZIP＋7 PNG＋receipt| M
    WI -.->|例外 exact receipt| M
    WT -.->|例外 exact receipt| M
    B <-->|同步模型＋姿態／PNG| R
```

## 各 AP 責任與路由

| AP | 責任 | 對外與私網 |
|---|---|---|
| OAuth2 Proxy | 唯一瀏覽器登入入口、同源 cookie、官方 bearer 注入及精確路由 | 預設 / 至前端；WorkBench 公開功能白名單；Image 五個互動路徑 |
| Workbench Web | React/Axios/18 locales、工作台、生成導引、組裝、Canvas 2D、PNG/metadata、管理 | 同源、無手動 token，不持模型原檔或內部 key |
| Workbench Backend | SSO/隊伍與角色授權、PG 任務和資產、MinIO 操作、同步 Render、AI callbacks | `/api/workbench/v1/{feature}/{function}`；internal 不公開 |
| Image Worker | PG 原子認領、全域/來源/Worker quota、重派、退避、receipt 核對 | 私網 `/api/image2cad/v1/reconstruction/execute` |
| Text Worker | PG 全域／Text quota、生成派送及異常核對 | 私網 `/api/text2cad/v1/generation/execute` |
| Render Service | CPU VTK offscreen、GLB/URDF、FK、量測 pick、尺寸、LOD、七視角、裁切 | 私網 `/api/render/v1/{action}`；即時 HTTP，無獨立生成 queue、不連主 PG |
| Image2CAD | Image/Video 分割、重建、一 Pod 一生成、輸出 GLB/七視角 | 5 條 A 互動 API；execute 僅私網 |
| Text2CAD | 無狀態 PromptCheck、多輪問題引導、最終 prompt → URDF ZIP＋七視角 | 私網 generation/prompt-check 和 generation/execute；LLM key 容量由上游管理 |

WorkBench 公開 feature allowlist：access、job、asset、editor、library、config、runtime、role、team。不得以整個 AP prefix wildcard 放行 internal。
Image A-only：`image/segment`、`video/upload`、`video/segment`、`video/propagate`、`video/preview`；皆在 `/api/image2cad/v1/`。公開 A-only key 與私網 key 嚴格分開。Callback `/api/workbench/v1/internal/job-callback` 使用內部 X-API-Key + X-Provider-Source，非公開路徑。

**重要現況：** 現行正式路由定義的 PromptCheck 是 Workbench Backend → Text2CAD 私網；最新改動讓前端管理會話歷史及 passed gate，不持久化會話，但仍沿用現有 Workbench 入口及 B2 代理，避免變更同事 API 或公開私網 key。如果未來改成 OAuth2 Proxy 直接轉發 PromptCheck，需要同事及企業網關正式確認公開邊界，本版不變更對方接口。

## 最新驗證與發版界限

- 匯入 hotfix 在原分支，Render 354 通過、8 套既有 vendor URDF fixture 可解析；合法 optional 材質擴充 fallback 保留核心幾何/貼圖與原始檔，特殊 extension shading 不保證等效。
- API 真 HTTP + VTK 驗證 GLB 及 URDF ZIP/7z（GLB visual＋STL collision）七圖與拒絕危險輸入；真 PostgreSQL 16.2 + Alembic + Moto S3-compatible HTTP + VTK 持久化案例通過。此非原生 MinIO 或公司實際失敗檔案的驗證。
- 12/30 上午 main 的三倉 CI 已通過（API `468d095`、Render `2c60fd2`、FE `9a9364c`）：真 PG／MinIO／Render 與隔離 OAuth2 瀏覽器驗收，CAD 為合成 provider。10 表／134 欄現行 schema 仍須在公司環境部署驗證；公司正式 SSO/AI、gateway 及容量不等同已驗收。日常交付以當日 fix 經 CI 後合併 main 為準。

### 來源
- [V2.4 系統架構與 PG](Workshop_V2.4_Architecture_and_PG.md)
- [Workbench API](Workshop_Platform_API_v2.4.md)
- [Image2CAD V2.4](Image2CAD_API_v2.4.md)
- [Text2CAD V2.4](Text2CAD_API_v2.4.md)

0017／0018 增量：資產 `source_material` 保存正式生成最終文字或實際使用的 Image/Video 圖片（Video 16張影格）與配對最終 mask（資產私有 MinIO 指標）；模型覆寫與軟刪不修改來源，待檢視候選保留至明確決定；明確廢棄依既有政策清理。影片原片僅 Provider 暫存；四個互動路由不變，propagate 回16組，正式 Worker 讀 ZIP/selection 而非 MP4，外部 execute/回調外層不變。

0018：多照片上限 16，沿用既有資料模型與 API，保留獨立總量與像素安全預算。0017 結構圖與 ERD 欄位未改動。

### 12/30 晚間：限制決議與配置邊界
- **資料流／服務路由不增。** Verify 僅驗完整性及有界可靜態驗證的 GLB/URDF ZIP 內容，不因 Render busy 重畫或觸發 AI 重派。模型/七圖持久化與 attempt fence 不變，實際 native codec、材質與幾何能力由既有 Render 編輯路徑檢查。
- **營運值與實際服務容量分開。** job_runtime_config 設定正式生成、交付、對帳及派送退避；common_configs.workbench_policy 設定 PromptCheck、互動 BUSY backoff、裁切、多圖及 editor deadline；新 claim/operation 快照，Provider/Ingress/K8s 仍需實測獨立硬上限。
- **無狀態影片路由保持原樣。** 影片選擇後背景 upload、前端常駐播放/暫停直接打點、segment mask 預覽、propagate → masked MP4 播放，確認 16 組真實影格+mask 才 job/create；沒有新增 session 或 capture API。
- 詳見 [73 項限制的十輪決議](Workbench_Restrictions_Decisions_20261230.md)。
