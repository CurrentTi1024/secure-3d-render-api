# Robotic Workshop 7 AP architecture · V2.3

![七 AP 架構](workshop-seven-ap-architecture.png)

## Mermaid source

```mermaid
flowchart LR
  subgraph Browser["使用者 / 官網"]
    F["01 FrontEnd<br/>React 18 · Axios · Canvas 2D<br/>分割、任務中心、3D 組裝"]
    G["官網 Gateway / SSO<br/>既有身份與精確路由限制"]
  end
  subgraph Pod["Workshop Deployment · 4 Pods，每 Pod 3 容器"]
    B["02 Backend<br/>FastAPI · SQLAlchemy asyncpg<br/>隊伍 / Job / 資產 / 公共庫 / 設定"]
    IW["03 Image2CAD Worker<br/>認領、lease/fence、輪詢<br/>檔案驗收、計算配額釋放"]
    TW["04 Text2CAD Worker<br/>相同 Job/Attempt，獨立來源配額<br/>Text provider adapter"]
  end
  subgraph Private["獨立私有 AP"]
    R["05 Render Service<br/>VTK · CPU Mesa/llvmpipe<br/>位姿、關節、量測、PNG<br/>無 Job queue"]
    I["06 Image2CAD Service<br/>圖/影片分割追蹤、3D 重建<br/>GLB + 6 PNG"]
    T["07 Text2CAD Service<br/>Prompt → GLB / URDF + 6 PNG<br/>正式 upstream 契約待聯調"]
  end
  P[("PostgreSQL · 9 tables<br/>Job/attempt、全域與來源配額<br/>隊伍、資產、library、共同設定")]
  M[("Private MinIO<br/>input、model、6 view、assembly<br/>同 assetId 邏輯原子替換")]
  C[("Optional derived-only MinIO bucket<br/>HMAC / TLS / lifecycle<br/>Default off")];
  F -->|"同源導航／身份"| G
  G -->|"第一方 POST + Bearer"| B
  G -.->|"A 6 POST：互動分割<br/>不轉發 Token；ACL/限流"| I
  B <-->|"同步私有 POST /api/v1/render/...<br/>模型 bytes ↔ PNG / 量測"| R
  B <-->|"短交易，寫入待執行 Job"| P
  IW <-->|"認領、lease、fence、狀態／配額"| P
  TW <-->|"認領、lease、fence、狀態／配額"| P
  R -.->|"僅降面顯示 proxy，非原始幾何"| C
  IW <-->|"B execute / receipt<br/>同一 attempt UUID，無盲重送"| I
  TW <-->|"私有 Text provider adapter<br/>待正式服務聯調"| T
  B <-->|"私有 SDK：輸入 / 已存資產 / 組裝 / PNG"| M
  IW <-->|"核驗 GLB + 六 PNG / SHA"| M
  TW <-->|"核驗 GLB 或 URDF + 六 PNG"| M
  I <-->|"只讀指定輸入 / 寫指定 7 keys"| M
  T <-->|"私有 adapter 交付完整模型 + 六 PNG"| M
  classDef ui fill:#e7f1ff,stroke:#2475d5,color:#18324b
  classDef worker fill:#f1edff,stroke:#7761c8,color:#262145
  classDef storage fill:#e8f5f1,stroke:#14856f,color:#163e36
  class F,B,R ui
  class IW,TW,I,T worker
  class P,M,C storage
```

## 功能與責任（七個 AP，不含 Gateway 與資料服務）

| AP | 職責 | 對接 |
|---|---|---|
| FrontEnd (React 18/Axios/Canvas2D) | 分割互動、產出任務、六視圖驗收、3D 組裝與校準 | 官網同源入口 → Backend；交互分割經 Gateway 到 Image2CAD Service |
| Backend (FastAPI/SQLAlchemy) | 官方身份、隊伍隔離、Job API、資產/配置、Render 代理、私有檔案 | PostgreSQL / MinIO、同步 Render |
| Image2CAD Worker | 圖片/影片任務認領、限流、重建 execute/receipt、輸出完整性核驗 | PG / MinIO / Image2CAD Service |
| Text2CAD Worker | 文字來源任務認領與獨立配額，文字 provider adapter | PG / MinIO / Text2CAD Service |
| Render Service | 實際使用者的伺服器同步 3D 渲染、尺寸、關節、量測 | Backend 私有 HTTP；不介入 AI 生成 |
| Image2CAD Service | 交互分割、視頻追蹤及模型重建；直接產出 GLB 與六 PNG | 官網 Gateway / Image Worker / MinIO |
| Text2CAD Service | 由 Prompt 生成 GLB 或 URDF 與六 PNG | Text Worker / MinIO；正式協議仍待對端確認 |

**架構部署**：Backend API 和兩種 Worker 在同一 Deployment 的三個容器內，四副本共用九表 PostgreSQL，不是三套獨立配額。初始值每 Worker 2、全域 4、來源各 2、新啟動 2/60 秒；熱調整由 PG 控制。Render 獨立、同步、不進 Job queue。

**信任邊界**：只有前端與第一方 Backend 的業務 POST 使用網站 Bearer；Image2CAD 交互由官網已驗證 Gateway ACL 保護，不傳工作台 token；Worker → Image2CAD 重建/回執僅內網路由；Backend → Render 使用獨立的內網服務憑證。瀏覽器永遠不接收私有 MinIO key、原始 GLB/URDF 或預簽 URL。

**狀態**：AI 模型確認 delivering / 可信 succeeded / failed 才釋放計算名額；七檔案實際核驗完成才顯示待驗收。未知回執保留名額、依契約對帳，不重建新 UUID。

**驗收邊界**：本機驗收及壓測證據依 `implementation-verification-v2.3.md`。此圖不是正式官網身份、模型服務、公司 MinIO 和目標 K8s 已驗收的聲明。完整 API 見 [Image2CAD](Image2CAD_API_v2.3.md)、[Platform/Render](workshop-platform-api-v2.3.md)，PG ERD 與任務狀態機見 [PG V2.3](workshop-pg-v2.3.md)。


**選配跨 Pod 降面快取**：僅 Render 使用獨立 MinIO bucket 的衍生顯示 GLB（workspace UUID 隔離 / HMAC / TLS / 最小權限 / lifecycle），不讀寫主資產 bucket、不改動原始幾何。預設關閉；本機隊伍隔離與 TLS/IAM 測試通過；企業 IAM、TLS、實際負載核准後才啟用。它不是第八個 AP。
