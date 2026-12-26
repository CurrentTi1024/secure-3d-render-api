# V2.4 一鍵 Compose：本機與公司環境

**唯一有效版本：V2.4。** 包含兩個 callback 生成鏈、Text2CAD Prompt Check、七張原生預覽、受保護 Render 與平台 API。三倉需同步 checkout 本次 `feat/workshop-v24-compose`（或同一批已合併的 main）；不要混用 V2.3 介面或舊前端。`compose.yaml` 位於 API 倉庫根目錄，是三倉唯一跨服務啟動入口；既有 K8s 範例仍是正式叢集不同的部署方式，並非第二套規格。

## 五個服務及網路

```mermaid
flowchart LR
    U[LAN 瀏覽器 / 公司正式入口] -->|單一公開 Web 位址| W[Web / Nginx]
    W -->|同源 POST /api/v1| A[API]
    W -->|A 路徑：分割 / 影片| I[外部 Image2CAD]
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
| web | 8080 | `HOST_BIND_IP:WEB_PORT` 唯一 |
| api | 8000 | 否；web 走 edge bridge；backend alias `api-private` |
| image-worker | `python -m workshop_api.bootstrap --scope image_video` | 否 |
| text-worker | `python -m workshop_api.bootstrap --scope text` | 否 |
| render | 8921 private POST，原生健康檢查 | 否 |

本機 `local` profile 另有 PG16、MinIO、一次性 `local-prepare`；`fixture` profile 只供合成測試，另啟 image/text 兩個固定 IP 合成 provider（不是 AI 推論服務）。公司兩種 profile 均不啟用，只有上述五服務。Backend 與 edge bridge 隔離；callback 以共用 X-API-Key 及來源列舉、PG fence 驗證，不以固定 IP/CIDR 白名單認證；API 不信任轉送 header，Web 禁止私有 callback/execute/receipt/Prompt Check/Render/ready 路徑，HTTP API 使用精確 POST 路徑。App 進程啟動只驗 schema/協議/授權設定，不自動 migration。

## 1. 本機（同一個可信 LAN；合成資料測試）

三個倉庫同級（預設 `secure-3d-render-api`、`secure-3d-render-frontend`、`secure-3d-render`）。先在 API 倉庫根目錄執行：

```powershell
python scripts/init-local-compose.py --host 192.168.1.10 --port 8080
# 上面的 IP 只是示例，填本機 LAN IPv4；不自動掃描網路或辨識 IP。
docker compose up -d --build
docker compose ps
```

初始化工具只建立新 `.env`，用密碼學 RNG 產生 PG、MinIO、內部服務密鑰與合成身份憑證，不輸出密鑰、不修改已存在的 `.env`。亦可手動複製 `.env.local.example` 到 `.env`，替換示例 IP 和所有 `REPLACE_...`，同時設定 `DATABASE_URL` 使用同一個 PG 密碼。以後啟動直接 `docker compose up -d`；程式碼有變才加 `--build`。若在不同名稱的 worktree，改 `.env` 的 `FRONTEND_CONTEXT` / `RENDER_CONTEXT`。

- Web 使用 `WORKSHOP_ORIGIN`（例如 `http://192.168.1.10:8080`），必須與 `WEB_PORT` 和分享的 URL 一致；`HOST_BIND_IP=0.0.0.0` 僅代表 Web 監聽全部主機介面，不是分享網址。若平台支援，可用 `--bind <同一 LAN_IP>` 只監聽指定網卡。前端所有業務 API 都是同源相對路徑，無須硬編譯 IP；要換機器就改 `.env` 三項、重建/重啟配置即可。主機容器以 `0.0.0.0` 監聽；容器內部健康檢查用 localhost，不是給同學連的網址。
- 合成身份只接受自己 `.env` 內的隨機 `WORKSHOP_FIXTURE_TOKEN`，使用者手動輸入，前端只保留記憶體；非 admin，不會自動登入，也不使用官方帳密。只分享給可信同學及合成測試資料。HTTP LAN 不加密，勿放真實模型、公司 Token 或私密資料，不向 Internet 開防火牆或轉發。未授權使用者不能取得受保護模型；fixture 圖片/影片僅是合成示意，不是實際模型生成效果。
- 本機預設使用本機已驗證的 `workshop-v2-minio:2025-10-15`（由 Render 的已定版 `benchmarks/minio-test.Dockerfile` 以 Go 1.24 與固定 source tag 建立）。官方 registry 拉取在此環境未成功；全新的機器若沒有此映像，先依可用網路建置一次，或設定 `MINIO_IMAGE` 為已驗證兼容映像：

```powershell
docker build -t workshop-v2-minio:2025-10-15 -f ../secure-3d-render/benchmarks/minio-test.Dockerfile ../secure-3d-render
```

- 本機 `local-prepare` 必須精確連到 Docker 內 `postgres:5432/workshop_local` 和 `minio:9000/workshop-local`，拒絕外部目標；先 migration 至 0009、只在空本機資料庫選新版 callback、建立私有 Bucket、seed 合成隊伍。V2.4 既有 DB 任務不自動重寫。合成測試的 poll/window 快速化只在無任務且 fixture mode；正式庫遷移速率 barrier 不會清除。PG/MinIO 未發布主機端口；local root 憑證獨立於公司 runtime credentials，未填 local MinIO 憑證直接停止而不使用預設密碼；具名 volume 保留，`docker compose down` 只停止服務（不要使用 `-v`，除非明确要刪除隔離本機資料）。
- Render 1 CPU / 2GiB memory+swap limit，單 native admission，完整幾何完整性校驗和七視角；`WORKSHOP_SURFACE_EDIT=0` 預設關閉。僅有經資格確認的部署才改 `1`（API + Render 同步），閉合實體挖空不是功能。此配置不是正式容量 SLA。
- 若 Windows Docker Desktop 在 `0.0.0.0` publish 健康但實體 LAN IP 仍無法連線，先檢查 Docker Desktop host listener、公司網路 ACL 和 Windows 防火牆（不自動變更）。本次驗收曾透過只綁指定 LAN IP 的臨時 TCP relay 轉到內部 Docker Web port，瀏覽器仍使用實際 LAN IP origin；此為 Windows 網路問題的測試 workaround，不是 Compose 必要服務、不適用於公司上線、也不表示其他 LAN 客戶端已核准通行。Linux 正常網路部署不需要 relay。

Windows **僅合成 fixture** 的可重現臨時 workaround：若 Docker 已確認 loopback Web 健康、直接 LAN port 仍失敗，可將 `.env` 的 `WEB_PORT=52960` 當作內部 Docker port、`WORKSHOP_ORIGIN=http://192.168.1.10:52962` 當作真正公開給同學的 URL（換成自己的 LAN IP）；重新執行 `docker compose up -d` 後，用已安裝 Node 執行：

```powershell
$env:WORKSHOP_COMPOSE_FIXTURE='1'
node tests/compose/windows-fixture-lan-relay.mjs 192.168.1.10 52962 52960
```

relay 僅綁明確 RFC1918 IP、要求目標 Web 回傳健康與 fixture runtime marker、限 32 連線且 依 runtime-config 前端等待時間 +15 秒、最少 180 秒、上限 1515 秒的 idle timeout，不修改防火牆；按 Ctrl+C 結束。瀏覽器實際 URL 為 LAN IP:52962，內部 loopback 只作本機轉送。絕不以此 helper 代理正式 API、Render 或公司登入。若其他同學的機器仍無法連，需要運營者確認同一網段、ACL 和正式核准的 inbound rule，絕不隨意對全網開放。


## 2. 公司：既有 PostgreSQL / MinIO，不啟動本機 storage

私網服務之間使用唯一 X-API-Key 頭；production（預設）須 32..512 ASCII URL-safe [A-Za-z0-9_-]，正式環境僅有兩個互不相同的值：WORKSHOP_INTERNAL_API_KEY（私網服務共用）與 IMAGE_CAD_BROWSER_API_KEY（公開 A-only）。明確 development 才可各自使用 test-internal、test-browser 或強密鑰，禁止互換。Vault 同步/注入的 Secret 僅在實際必要服務透過 secretKeyRef 使用，不提交正式密鑰、不送瀏覽器、不記錄 header 值。回呼另需 X-Provider-Source: image_video 或 text，共同密鑰核驗、來源列舉及 PG source fence（共用密鑰不識別個別服務）；無效/重複/不匹配回 HTTP403。固定私網 HTTPS、精確路由、NetworkPolicy、官網 Bearer/portal gate 仍必要。來源 IP 或 CIDR 不再作應用認證。

複製 `.env.company.example` 為該 checkout 的 `.env`（若已有本機環境，先保護原 .env，勿覆寫後誤操作資料）。**`COMPOSE_PROFILES=`、`WORKSHOP_COMPOSE_LOCAL_STORAGE=0`、`WORKSHOP_FIXTURE_MODE=0`**（勿以 shell 的舊 profile 覆蓋 .env；LOCAL_PG_PASSWORD、LOCAL_MINIO_* 保持空白）。設定 `DATABASE_URL`（不用 DSN query 或明碼連線；密碼 URL encode）、`MINIO_ENDPOINT_URL`、Bucket/least-privilege credentials、`PG_CA_FILE` / `MINIO_CA_BUNDLE`（可用系統 CA 或公司 CA 掛載）、provider origins、WORKSHOP_INTERNAL_API_KEY / IMAGE_CAD_BROWSER_API_KEY（Vault 同步 Secret 或核准的本機秘密注入）、WORKSHOP_ENV=production、真實公司 identity factory 與離線權威 roster JSON。`.env` 只留在部署機，勿提交、勿貼到聊天室或 CI 日誌。把 adapter Python 模組放到 `WORKSHOP_ADAPTER_DIR`（預設 `./.local/adapters`），憑證放 `WORKSHOP_CERT_DIR`，已驗證的 cutover report 放 `WORKSHOP_CUTOVER_DIR`；都是唯讀掛載，無底層官方串接假設。

`WORKSHOP_ORIGIN=https://<公司正式網址>` 必須符合正式 HTTPS gateway。公司既有 OAuth2 Proxy 登入/ACL 後，六個 A 路徑直接代理至 Image2CAD，無 Workshop Backend relay。前端正式環境透過 IMAGE_CAD_BROWSER_API_KEY 注入 window.workshopDeployment.imageCadBrowserApiKey 傳專用公開 A-only X-API-Key；VITE_IMAGE_CAD_BROWSER_API_KEY 僅限 development fallback；公司 OAuth2 Proxy 可能轉發 Authorization 與 Cookie，Image2CAD A 路由必須忽略且不得使用、記錄或轉發。不得使用私網密鑰、不能把此 key 當使用者認證，provider 不得讓它呼叫 execute / receipt / callback。正式環境不提供預設 fallback；development 的 test-browser 只限合成測試。若使用獨立 Nginx Web，保留既有 trusted gateway proof：外部 gateway 清除使用者自帶 X-Workshop-Gateway-Key 再注入核准 WORKSHOP_GATEWAY_SHARED_SECRET，Web 直接代理 A 並轉送 browser key，移除 Authorization/Cookie；本機合成 fixture 唯一可繞 gate，仍不可繞 A-only key。禁止直曝未經 ACL 的 Web／provider；TLS SNI/CA 驗證及限流不可停用。公司正式私網 callback 獨立路徑必須驗證 X-Provider-Source＋共同私網 key，Web 永遠不代理 callback，不把 API 或 Render 開為公網 port。公司既有 K8s 私網服務規範參考 [正式部署](README.md)。

公司前端設定 WORKSHOP_AUTH_MODE=proxy（runtime window.workshopDeployment.authMode="proxy"）：C 請求不自行帶 Authorization，由已登入的 OAuth2 Proxy 注入正式 Bearer，Workshop API 仍逐次驗證。預設 token 模式保留既有 token bridge；切換不改權限規則。

公司 DB 不會由 `docker compose up` 初始化或修改 schema，需先由 DBA 進行受控 migration/role grant/preflight、legacy reconciliation、有權威來源的 roster sync、protocol cutover（依 [Image2CAD](../../docs/v2.4/Image2CAD_V24_Deployment_Runbook.md) / [Text2CAD](../../docs/v2.4/Text2CAD_V24_Deployment_Runbook.md) runbook），公司 Bucket 必須已建且 private。不要使用 local-prepare 對公司資料庫；對已運行的 schema 先備份、審查並按 migration owner 權限執行。受控 migration 指令（由 DBA 透過環境注入專有連線，不把密碼寫在命令列）：

```powershell
# 已設定 WORKSHOP_MIGRATION_DATABASE_URL 至 host 環境，且確認目標及備份。
docker compose run --rm --no-deps -e WORKSHOP_MIGRATION_DATABASE_URL -e WORKSHOP_DATABASE_CA_FILE=/run/workshop-certs/company-ca.pem api python -m alembic upgrade head
docker compose run --rm --no-deps api python -m workshop_api.preflight
docker compose run --rm --no-deps -v /approved/roster.json:/run/roster.json:ro api python -m workshop_api.roster_sync --file /run/roster.json --expect-count 75
docker compose run --rm --no-deps -v /approved/roster.json:/run/roster.json:ro api python -m workshop_api.roster_sync --file /run/roster.json --expect-count 75 --apply
# 已完成兩條 callback 來源與路由資格驗證後：
docker compose up -d --build
docker compose ps
```

## 3. 驗收、停機與錯誤排查

```powershell
python scripts/verify-compose-config.py
python -m pytest -q tests/test_compose_deployment.py tests/compose/test_producer.py
docker compose ps
docker compose logs --tail=50 api render image-worker text-worker
# 不要在有使用者進行生成時直接強制 kill；Worker 有持久 lease/fence 恢復。
docker compose down
```

`verify-compose-config.py` 解析兩個 env template：本機十個服務、公司五個、唯一 Web host port、worker scopes、Render budget、私網 X-API-Key 各服務僅獲得實際需要的密鑰，Web 僅公開專用 A-only browser key（不取得私網 Image/Text/Render key），合成登入 token 不傳 provider/Render、公司沒有 fixture/PG/MinIO 啟動。CI 亦跑此 gate 和新安全單測。真實外部 CAD/官方 SSO/公司 MinIO-PG TLS/實際 K8s 容量仍是外部資格驗收，不可把合成 provider 和本機測試當作已達 PROD。

本次實際本機／外部 stand-in 驗收、跨倉缺陷修正與可重跑 Chromium harness：[完整實測記錄](../../docs/v2.4/Compose_Integrated_Verification_20261224.md) · [機器驗收摘要](../../docs/v2.4/Workshop_V2.4_Compose_Verification_20261224.json)。

### Prompt Check 等待設定

`.env` 中 `WORKSHOP_PROMPT_CHECK_TIMEOUT_SECONDS=300`；Gateway 與前端環境變數留空時分別自動採用 API + 60 秒與 Gateway + 30 秒。可顯式設定 `WORKSHOP_PROMPT_CHECK_GATEWAY_TIMEOUT_SECONDS`、`WORKSHOP_PROMPT_CHECK_FRONTEND_TIMEOUT_SECONDS` 覆蓋，Web 將檢查範圍與先後順序，前端 runtime-config 只含公開數值、不含憑證。變更後以 `docker compose up -d --force-recreate api web`，不需重新 build。外部公司 Ingress 必須至少達到配置的 Gateway 值。詳細界限及安全回復見 [Text2CAD runbook](../../docs/v2.4/Text2CAD_V24_Deployment_Runbook.md)。

### 每 AP PG 連線池

在 `.env` 分別設定 `WORKSHOP_API_PG_POOL_SIZE`/`WORKSHOP_API_PG_MAX_OVERFLOW`、`WORKSHOP_IMAGE_WORKER_PG_POOL_SIZE`/`WORKSHOP_IMAGE_WORKER_PG_MAX_OVERFLOW`、`WORKSHOP_TEXT_WORKER_PG_POOL_SIZE`/`WORKSHOP_TEXT_WORKER_PG_MAX_OVERFLOW`。預設 4/2、2/1、2/1，Compose 給各 process 統一鍵名 `WORKSHOP_PG_POOL_SIZE`（1–100）和 `WORKSHOP_PG_MAX_OVERFLOW`（0–100）。調整後 `docker compose up -d --force-recreate <api|image-worker|text-worker>`；不用 build。詳見 [容量估算與 K8s 部署](README.md)。
