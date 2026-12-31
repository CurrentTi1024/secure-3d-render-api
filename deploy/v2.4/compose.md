# V2.4 一鍵 Compose：本機與公司環境

**唯一有效版本：V2.4。** 包含兩個 callback 生成鏈、Text2CAD Prompt Check、七張原生預覽、受保護 Render 與平台 API。三倉需同步 checkout 本次 `feat/workbench-20261227-ap-prefix-rbac`（或同一批已合併的 main）；不要混用 V2.3 介面或舊前端。`compose.yaml` 位於 API 倉庫根目錄，是三倉唯一跨服務啟動入口；既有 K8s 範例仍是正式叢集不同的部署方式，並非第二套規格。

## 五個服務及網路

```mermaid
flowchart LR
    U["瀏覽器（同源 Cookie）"] -->|"SSO；公開唯一路由"| O["既有 OAuth2 Proxy／本機 Dex"]
    O -->|"靜態頁面與資源"| W["Web / Nginx"]
    O -->|"C：精確業務 POST＋注入正式 Bearer"| A["Workbench backend：驗證 Bearer / PG roster + user_roles"]
    O -->|"A：六條精確分割路由＋公開 A-only Key"| I["Image2CAD"]
    A -->|私有同步 HTTP| R[Render]
    A --> P[(PostgreSQL)]
    A --> M[(MinIO)]
    P --> IW[Image/Video Worker]
    P --> TW[Text Worker]
    IW --> I
    TW --> T[外部 Text2CAD]
    A -->|Prompt Check| T
    I -->|私有 callback| A
    T -->|私有 callback| A
    I --> M
    T --> M
```

| 服務 | 容器內部 | 對主機開放 |
|---|---|---|
| web | 8080 | 僅靜態資源；OAuth2 Proxy 後方（本機 overlay 不直接發布 Web） |
| api | 8000 | 不公開；OAuth2 Proxy 精確 C 路由及 backend alias api-private |
| image-worker | `python -m workshop_api.bootstrap --scope image_video` | 否 |
| text-worker | `python -m workshop_api.bootstrap --scope text` | 否 |
| render | 8921 private POST，原生健康檢查 | 否 |

本機 `local` profile 另有 PG16、MinIO、一次性 `local-prepare`；`fixture` profile 只供合成測試，另啟 image/text 兩個固定 IP 合成 provider（不是 AI 推論服務）。公司兩種 profile 均不啟用，只有上述五服務。Backend 與 edge bridge 隔離；callback 以共用 X-API-Key 及來源列舉、PG fence 驗證，不以固定 IP/CIDR 白名單認證；API 不信任轉送 header，Web 禁止私有 callback/execute/receipt/Prompt Check/Render/ready 路徑，HTTP API 使用精確 POST 路徑。App 進程啟動只驗 schema/協議/授權設定，不自動 migration。

## 1. 本機瀏覽器驗收與隔離後端測試

三個倉庫使用同版 API、frontend、render checkout。在 API 根目錄一條命令啟動真正 OAuth2 Proxy + Dex、五個核心服務、隔離 PG／MinIO 與兩個合成 CAD provider：

```powershell
python tests/compose/oauth2/start.py
```

預設 loopback 沒有 LAN 暴露；按輸出的 URL 進行 OAuth2 登入，預設 Web 入口 http://127.0.0.1:52980/，Dex 52981。helper 隔離建立環境檔、依序 build 共享 API 與測試 adapter/Web/Render，再啟動並匯入兩組合成隊伍，不需手動輸入 token。登入用合成帳號，詳見 [OAuth2 fixture](../../tests/compose/oauth2/README.md)；非正式公司 SSO。

### 明確允許的可信私網測試

```powershell
python tests/compose/oauth2/start.py --name oauth2-lan --host <private-ip> --allow-private-lan --proxy-port 52982 --dex-port 52983 --backend-subnet 172.31.250.0/24
```

請替換為真正 RFC1918 IP，指定未使用的 port/subnet，僅使用核准的私人 LAN、合成帳號及資料；不要對 Internet 或公司網路開放。私人 DNS 可另指定 `--bind-ip`。前端/API 位址不寫死；使用 helper 的同源入口 URL。不同 worktree 可於首次啟動前指定 frontend/render context。關閉、再啟動與驗收命令以 fixture guide 為準。

### 核心服務／後端回歸（非瀏覽器登入入口）

`scripts/init-local-compose.py` 與 base `docker compose up -d --build` 保留給隔離的 backend regression；不提供手動 token 登入或替代 OAuth2 Proxy。不得把 base Web 直接當工作台入口。啟動本機 profile 後立即執行
`docker compose wait local-prepare`，須確認結束碼 0 才能開始驗證。
若失敗，讀取 `docker compose logs local-prepare` 並停止使用未完成初始化的服務。
正式 OAuth2 測試 overlay 將 local-prepare 設為硬性依賴；公司 profile 不啟動該服務。

本機 storage 只允許連到 Docker postgres:5432/robotic-3d-workbench 與 minio:9000/workshop-local；local-prepare 不可操作公司資料庫。migration head `0026_library_asset_type`、callback 模式、私有 bucket 與合成資料需依啟動流程完成。1 CPU／2GiB Render 測試預算；裁切預設啟用，必須有實際有限 cgroup memory ≥2GiB 及 WORKER_MAX_INFLIGHT=1 才允許執行；真實 SLA 需目標環境驗收。不要使用 docker compose down -v 清除保留的資料，除非確定要移除隔離 fixture。公司環境不使用 fixture、Dex 或本機 storage。

[最新本機整合證據](../../docs/v2.4/Final_Integration_20261226.json) 不代表公司實際 OAuth2、PG／MinIO、AI 服務或叢集性能已通過。
## 2. 公司：既有 PostgreSQL / MinIO，不啟動本機 storage

私網服務之間使用唯一 X-API-Key 頭；production（預設）須 32..512 ASCII URL-safe [A-Za-z0-9_-]，正式環境僅有兩個互不相同的值：WORKSHOP_INTERNAL_API_KEY（私網服務共用）與 IMAGE_CAD_BROWSER_API_KEY（公開 A-only）。明確 development 才可各自使用 test-internal、test-browser 或強密鑰，禁止互換。Vault 同步/注入的 Secret 僅在實際必要服務透過 secretKeyRef 使用，不提交正式密鑰、不送瀏覽器、不記錄 header 值。回呼另需 X-Provider-Source: image_video 或 text，共同密鑰核驗、來源列舉及 PG source fence（共用密鑰不識別個別服務）；無效/重複/不匹配回 HTTP403。固定私網 HTTPS、精確路由、NetworkPolicy、官網 Bearer/portal gate 仍必要。來源 IP 或 CIDR 不再作應用認證。

複製 `.env.company.example` 為該 checkout 的 `.env`（若已有本機環境，先保護原 .env，勿覆寫後誤操作資料）。**`COMPOSE_PROFILES=`、`WORKSHOP_COMPOSE_LOCAL_STORAGE=0`、`WORKSHOP_FIXTURE_MODE=0`**（勿以 shell 的舊 profile 覆蓋 .env；LOCAL_PG_PASSWORD、LOCAL_MINIO_* 保持空白）。設定 `DATABASE_URL`（不用 DSN query 或明碼連線；密碼 URL encode）、`MINIO_ENDPOINT_URL`、Bucket/least-privilege credentials、`PG_CA_FILE` / `MINIO_CA_BUNDLE`（可用系統 CA 或公司 CA 掛載）、provider origins、WORKSHOP_INTERNAL_API_KEY / IMAGE_CAD_BROWSER_API_KEY（Vault 同步 Secret 或核准的本機秘密注入）、WORKSHOP_ENV=production、真實公司 identity factory 與離線權威 roster JSON。`.env` 只留在部署機，勿提交、勿貼到聊天室或 CI 日誌。把 adapter Python 模組放到 `WORKSHOP_ADAPTER_DIR`（預設 `./.local/adapters`），憑證放 `WORKSHOP_CERT_DIR`，已驗證的 cutover report 放 `WORKSHOP_CUTOVER_DIR`；都是唯讀掛載，無底層官方串接假設。

`WORKSHOP_ORIGIN=https://<公司正式網址>` 必須符合正式 HTTPS gateway。公司既有 OAuth2 Proxy 登入/ACL 後，五個 A 路徑直接代理至 Image2CAD，無 Workshop Backend relay。前端正式環境透過 IMAGE_CAD_BROWSER_API_KEY 注入 window.workshopDeployment.imageCadBrowserApiKey 傳專用公開 A-only X-API-Key；VITE_IMAGE_CAD_BROWSER_API_KEY 僅限 development fallback；公司 OAuth2 Proxy 可能轉發 Authorization 與 Cookie，圖片 A 路由忽略 Authorization/Cookie；影片 A 路由須驗證代理簽署 ID token 並綁 owner，忽略 Cookie，兩者均不得記錄或轉發。不得使用私網密鑰、不能把此 key 當使用者認證，provider 不得讓它呼叫 execute / receipt / callback。正式環境不提供預設 fallback；development 的 test-browser 只限合成測試。正式 Web 僅提供靜態資源；不配置 API proxy、gateway shared secret 或內部密鑰。本機直接開發才允許獨立合成 relay；OAuth2 fixture 使用與正式相同的直連路由。禁止直曝未經 ACL 的 Web／provider；TLS SNI/CA 驗證及限流不可停用。公司正式私網 callback 獨立路徑必須驗證 X-Provider-Source＋共同私網 key，Web 永遠不代理 callback，不把 API 或 Render 開為公網 port。公司既有 K8s 私網服務規範參考 [正式部署](README.md)。

前端統一經 OAuth2 Proxy 登入並使用同源 Cookie；C 路由由 Proxy 注入正式 Bearer，Workshop API 仍逐次驗證。無手動 token 登入。

公司 DB 不會由 `docker compose up` 初始化或修改 schema，需先由 DBA 進行受控 migration/role grant/preflight、legacy reconciliation、有權威來源的 roster sync、protocol cutover（依 [Image2CAD](../../docs/v2.4/Image2CAD_V24_Deployment_Runbook.md) / [Text2CAD](../../docs/v2.4/Text2CAD_V24_Deployment_Runbook.md) runbook），公司 Bucket 必須已建且 private。不要使用 local-prepare 對公司資料庫；對已運行的 schema 先備份、審查並按 migration owner 權限執行。受控 migration 指令（由 DBA 透過環境注入專有連線，不把密碼寫在命令列）：

```powershell
# 已設定 WORKSHOP_MIGRATION_DATABASE_URL 至 host 環境，且確認目標及備份。
docker compose run --rm --no-deps -e WORKSHOP_MIGRATION_DATABASE_URL -e WORKSHOP_DATABASE_CA_FILE=/run/workshop-certs/company-ca.pem api python -m alembic upgrade head
docker compose run --rm --no-deps api python -m workshop_api.preflight
docker compose run --rm --no-deps -v /approved/roster.json:/run/roster.json:ro api python -m workshop_api.roster_sync --file /run/roster.json --expect-count 75
docker compose run --rm --no-deps -v /approved/roster.json:/run/roster.json:ro api python -m workshop_api.roster_sync --file /run/roster.json --expect-count 75 --apply --operator-nt APPROVED_OPERATOR_NT
# 已完成兩條 callback 來源與路由資格驗證後：
docker compose up -d --build
docker compose ps
```
瀏覽器登入驗收必須另經 OAuth2 Proxy；直接 Web 不是工作台登入入口。使用 [OAuth2 Proxy + Dex fixture](../../tests/compose/oauth2/README.md) 的完整啟動與登入命令。

## 3. 驗收、停機與錯誤排查

```powershell
python scripts/verify-compose-config.py
python -m pytest -q tests/test_compose_deployment.py tests/compose/test_producer.py
docker compose ps
docker compose logs --tail=50 api render image-worker text-worker
瀏覽器登入驗收必須另經 OAuth2 Proxy；直接 Web 不是工作台登入入口。使用 [OAuth2 Proxy + Dex fixture](../../tests/compose/oauth2/README.md) 的完整啟動與登入命令。
# 不要在有使用者進行生成時直接強制 kill；Worker 有持久 lease/fence 恢復。
docker compose down
```

`verify-compose-config.py` 解析兩個 env template：本機十個服務、公司五個、唯一 Web host port、worker scopes、Render budget、私網 X-API-Key 各服務僅獲得實際需要的密鑰，Web 僅公開專用 A-only browser key（不取得私網 Image/Text/Render key），合成登入 token 不傳 provider/Render、公司沒有 fixture/PG/MinIO 啟動。CI 亦跑此 gate 和新安全單測。真實外部 CAD/官方 SSO/公司 MinIO-PG TLS/實際 K8s 容量仍是外部資格驗收，不可把合成 provider 和本機測試當作已達 PROD。

本次實際本機／外部 stand-in 驗收、跨倉缺陷修正與可重跑 Chromium harness：[完整實測記錄](../../docs/v2.4/Compose_Integrated_Verification_20261224.md) · [機器驗收摘要](../../docs/v2.4/Workshop_V2.4_Compose_Verification_20261224.json)。

### Image2CAD 處理與傳輸逾時

分割與傳播預設各 120 秒，Provider 硬期限與 Web 的 `IMAGE_CAD_SEGMENT_TIMEOUT_SECONDS`、`IMAGE_CAD_PROPAGATE_TIMEOUT_SECONDS` 配合；Web 加 45 秒傳輸裕量，正式 OAuth2 Gateway 至少加 35 秒。正式生成的 Workbench deadline 改由 `workbench.common_configs` 的 `job_policy` 決定：`image_generation_timeout_seconds=600`、`text_generation_timeout_seconds=1800`、`delivery_timeout_seconds=120`、`reconcile_grace_seconds=60` 為初始化值，不含排隊／未授權 BUSY。以新 claim 的實際 DB 值快照為準。舊 generation／delivery／reconcile env 只供歷史 migration seed，不是運行期修改手段；Provider 本地硬截止需各自配置並驗證與實際 PG 值一致，claim ACK 不傳截止時間。最後對帳無有效結果即撤銷 Workbench 邏輯名額，不假設遠端算力已停止。

### Prompt Check 等待設定

`.env` 中 `WORKSHOP_PROMPT_CHECK_TIMEOUT_SECONDS=300`；為一次性 migration seed；上線後修改 PG，前端讀 access/context 有效 transport timeout。預設 API 300 秒、前端 390 秒、公司 Gateway 至少 360 秒。Base Compose 之 Gateway transport 預算預設 960 秒，但 [OAuth2 Proxy fixture](../../tests/compose/oauth2/README.md) 的實際 upstream timeout 是 420 秒，驗收預設配置，不代表 900 秒 PromptCheck 已端到端驗證。若 DBA 要使用完整 900 秒範圍，公司 Ingress 建議至少 960 秒，且需驗證所有中間層及關機 grace；不必伴隨每次 DB 更新重啟 Web。詳細界限及安全回復見 [Text2CAD runbook](../../docs/v2.4/Text2CAD_V24_Deployment_Runbook.md)。

### 每 AP PG 連線池

在 `.env` 分別設定 `WORKSHOP_API_PG_POOL_SIZE`/`WORKSHOP_API_PG_MAX_OVERFLOW`、`WORKSHOP_IMAGE_WORKER_PG_POOL_SIZE`/`WORKSHOP_IMAGE_WORKER_PG_MAX_OVERFLOW`、`WORKSHOP_TEXT_WORKER_PG_POOL_SIZE`/`WORKSHOP_TEXT_WORKER_PG_MAX_OVERFLOW`。預設 4/2、2/1、2/1，Compose 給各 process 統一鍵名 `WORKSHOP_PG_POOL_SIZE`（1–100）和 `WORKSHOP_PG_MAX_OVERFLOW`（0–100）。調整後 `docker compose up -d --force-recreate <api|image-worker|text-worker>`；不用 build。詳見 [容量估算與 K8s 部署](README.md)。

## 專用 Workbench Host 路由

| Prefix | Upstream |
|---|---|
| /api/workbench/v1/{access,job,asset,editor,library,config,runtime,role,team}/ | Workbench backend:8000（公開 POST；Bearer 由 OAuth2 Proxy 注入） |
| /api/image2cad/v1/{image/segment,video/upload,video/segment,video/propagate,video/preview} | Image2CAD（五條精確公開 A-only POST） |
| 其他 /api/* | 404（不回 SPA） |
| / | Frontend:8080（靜態資源與 React deep links） |

API 匹配優先；不需要網頁 path prefix。internal/job-callback、/health/*、reconstruction、Text2CAD、Render 不公開。AP/DB 全名 robotic-3d-workbench 不影響公開 API 短名稱 workbench 或根 Web 路徑。

API 與 Render 以 private GET /health/ready 作 Compose healthcheck；worker 用本機 marker exec readiness，API/Render GET /health/live 供 K8s liveness。正式 Web 對 /health/* 返回 404。

2026-12-29：裁切 API 營運開關由 PG `workbench_policy.surface_edit_enabled` 控制；舊 `WORKSHOP_SURFACE_EDIT` 只作遷移種子／Render 本地能力部署設定；development 明確使用本地 `WORKSHOP_SURFACE_SIGNING_KEY`（僅簽署 previewId，非傳輸 API key；production 不使用此值），production 照舊由 Vault 提供既有 WORKSHOP_INTERNAL_API_KEY。裁切本身不增加欄位；現行資料庫 migration head `0026_library_asset_type`（另為共同配置增加 remark）。

### 0021 動態營運策略與配置種子
- Workbench 邏輯 generation/delivery/reconcile、PromptCheck、editor timeout 和前台 BUSY 退避改由 PG common_configs 管理。詳細 keys／初始值／單位見 [配置單一來源與 seed](../../docs/v2.4/Workbench_Config_Authority_Audit_20261231.md) 與 [PG 字典](../../docs/v2.4/Workbench_PG_Schema.md)。舊 generation / delivery / reconcile / PromptCheck env 只供歷史 migration seed；正式 Workbench 讀 PG，不是運行期 override。Gateway／Provider 獨立 transport/hard timeout 仍須配合。
- DB 變更影響新操作，已授權執行快照不變。0021 只將 `migration:runtime_policies` 標記的舊 900 秒 Text 預設升為 1800 秒；保留既有 DBA 值與既有 scoped retry 設定。Image/Video 預設 600 秒、重派三次（30/60/90 秒）；Text 預設 1800 秒、重派一次（60 秒）。在開放 admission 前讀回實際 active DB rows，對比正式 Gateway、Browser transport 預算與 Provider 本地硬截止，claim ACK 不攜帶截止時間，不能假設同步。
- 裁切與多圖營運功能可從 workbench_policy 開關調整；Render 真實物理安全 gate、Provider ZIP 部署能力仍須成立。0021 不新增表，只增 `common_configs.remark`，seed 既有配置表；詳細歷史見 PG 字典。
