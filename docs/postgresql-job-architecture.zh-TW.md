# Robotic Workshop：PostgreSQL ERD 與 AI 任務執行規格

> 決策基線：2026-12-22（UTC+08）。本文件是目標規格，不代表現行 API、資料庫或上游已支援。舊 README 描述的是既有契約；適用範圍不同。

## 1. 定案

- 隊伍（賽事＋官網隊伍 ID）是資料隔離邊界，組別不是。個人是操作者，不是資產擁有者。
- API 與 AI Worker 同一 API repo/image，先規劃 4 Pods、每 Pod 兩個獨立容器；Worker 不需對外 Service。Render Service 保持獨立、同步 HTTP POST，只服務使用者操作。不建 Render Job、Render Worker 或 PG Render 並發欄位。
- AI 直接交付模型＋六視角。AI 名額在上游**確定終止**時釋放；交付收檔、驗證、儲存、使用者決策，不占 AI 名額。
- AI 結果轉已儲存模型只改狀態，同一資產、不複製檔案。編修覆蓋原 key，不建模型版本。匯入、生成、組裝全部使用 `assets`；Robot Library 獨立。
- 不建 `generation_assets`、`asset_versions`、`assembly_items` 或單獨檔案表；不導入 Redis/Celery、額外服務或新的權限副本。先驗證 PG 即可承擔的工作量。

## 2. ERD

```mermaid
erDiagram
  TEAM_WORKSPACES ||--o{ GENERATION_JOBS : owns
  TEAM_WORKSPACES ||--o{ ASSETS : owns
  GENERATION_JOBS ||--|{ JOB_EXECUTION_LOGS : attempts
  JOB_EXECUTION_LOGS o|--o| ASSETS : delivers
  ASSETS ||--o{ ASSET_WRITE_OPS : overwrites
  COMMON_CONFIGS ||--o{ ROBOT_LIBRARY_ASSETS : vendor
  COMMON_CONFIGS ||--o{ ROBOT_LIBRARY_ASSETS : category
  TEAM_WORKSPACES {
    uuid id PK
    text event_id
    text official_team_id
  }
  GENERATION_JOBS {
    uuid id PK
    uuid workspace_id FK
    text source_type
    text phase
    integer current_attempt_no
  }
  JOB_EXECUTION_LOGS {
    uuid id PK
    uuid job_id FK
    uuid workspace_id FK
    integer attempt_no
    text execution_state
    timestamptz due_at
    timestamptz lease_until
    timestamptz ai_slot_released_at
  }
  JOB_RUNTIME_CONFIG {
    text config_id PK
    integer worker_concurrency
    integer worker_global_concurrency
    integer admission_limit
  }
  ASSETS {
    uuid id PK
    uuid workspace_id FK
    uuid execution_id FK
    text source
    text kind
    text state
    text model_key
    jsonb preview_keys
    timestamptz deleted_at
  }
  ASSET_WRITE_OPS {
    uuid id PK
    uuid asset_id FK
    text state
    text expected_checksum
  }
  COMMON_CONFIGS {
    uuid id PK
    text config_group
    text config_key
    jsonb value_json
    timestamptz deleted_at
  }
  ROBOT_LIBRARY_ASSETS {
    uuid id PK
    uuid vendor_config_id FK
    uuid category_config_id FK
    text status
    text model_key
    jsonb preview_keys
  }
```

`job_runtime_config` 是部署共用控制列，不做外鍵。組裝的物件引用在 MinIO `assembly.json`，不是 PG 外鍵，由 API 在儲存／載入時驗證。圖是概要，以下規則為準。

## 3. 欄位、限制與索引

共通：應用產生 UUID；時間用 `timestamptz`、UTC；金額／任意量綱與 JSON 皆不拿來表達狀態。除標明可空外，欄位必填；未列預設的業務資料由服務提供。命名約束，狀態先用 `text + CHECK`；不可把軟刪除做成 FK 級聯。`created_at/updated_at` 由寫入路徑一致設定；時間戳不用外部牆鐘判斷 lease，以 PG 時間為準。

| 表 | 欄位與約束 | 主要索引／存取 |
|---|---|---|
| `team_workspaces` | `id uuid PK`、`event_id text`、`official_team_id text`、`created_at`。`UNIQUE(event_id, official_team_id)`；不把組別、隊員名單和權限複製進來。 | 以賽事＋隊伍唯一取 ID；變更官網名稱不改 key。 |
| `generation_jobs` | `id`、`workspace_id FK`、`created_by text`、`client_request_id uuid`、`request_fingerprint text`、`source_type text CHECK in (image_video,text)`、`input_payload jsonb`（驗證後的提示詞或素材引用，不存影像 blob 或憑證）、`phase`、`current_attempt_no int > 0`、`created_at/updated_at`。`UNIQUE(workspace_id, created_by, client_request_id)`；同 id 不同 payload 拒絕。`UNIQUE(id, workspace_id)`；`(id,current_attempt_no)` 對 execution 的延遲 FK，建立時同筆交易寫 job/attempt。 | `(workspace_id, created_at DESC, id DESC)`；狀態／來源複合索引只在 EXPLAIN / 實測需要時新增。 |
| `job_execution_logs` | `id`、`job_id`、`workspace_id`、`attempt_no int`、`execution_state`、`provider_request_id uuid UNIQUE`、`provider_job_id text NULL`、`ai_slot_owner text NULL`、`ai_slot_acquired_at/ai_slot_released_at NULL`、`provider_finished_at NULL`、`due_at NULL`、`lease_owner text NULL`、`lease_until NULL`、`fence bigint DEFAULT 0`、`step_retry_count int DEFAULT 0`、`started_at/finished_at NULL`、`error_code/error_detail NULL`（排除憑證與短效 URL）。`(job_id,workspace_id)` 複合 FK；`UNIQUE(job_id,attempt_no)`、`UNIQUE(id,workspace_id)`；同一 Job 最多一筆非終態 execution（部分唯一索引）。部分唯一上游 ID 以已驗證契約的命名空間為範圍；如果多 provider 才增加命名空間欄位。 | 可執行狀態的 `(due_at,id)` 部分索引；未釋放 slot 的部分索引用於 cap；送單窗口用 `ai_slot_acquired_at`。同 execution 只送一次，除非上游證實同 id 冪等。 |
| `job_runtime_config` | `config_id text PK CHECK (= 'generation')`、`worker_concurrency`、`worker_global_concurrency`、`admission_limit`、`admission_window_seconds`、`active_poll_seconds`、`callback_fallback_seconds`、`lease_seconds`、`heartbeat_seconds`、`provider_age_alert_seconds`、`max_fetch_retries`、`updated_at/updated_by`。CHECK：正數及合理範圍；admission 可 0；heartbeat < lease。 | 單列主鍵、短交易鎖定。設定下修不驅逐已送單。 |
| `assets` | `id`、`workspace_id FK`、`created_by`、`source CHECK in (ai, upload, assembly)`、`kind CHECK in (single, assembly)`、`state CHECK in (staging, pending_review, saved, discarded)`、`execution_id uuid NULL UNIQUE`（若且唯若來源 AI，`(execution_id,workspace_id)` 複合 FK）、`name text`、`bucket text`、`model_key text`、`format text`、`size_bytes bigint NULL`、`checksum text NULL`、`preview_keys jsonb DEFAULT '{}'`、`preview_status CHECK in (absent, ready, stale)`、`scale_xyz jsonb DEFAULT '[1,1,1]'`、`deleted_at NULL`、`created_at/updated_at`。`UNIQUE(bucket,model_key)`。待確認必須 AI、模型驗證完成且六視角齊；軟刪除只用在 saved。組裝直接儲存時可為 assembly 來源；匯入的組裝要依實際格式驗證，不能只靠名稱分類。 | 列表 `(workspace_id,kind,updated_at DESC,id DESC) WHERE state='saved' AND deleted_at IS NULL`；待確認計數 `(workspace_id) WHERE state='pending_review' AND deleted_at IS NULL`。 |
| `asset_write_ops` | `id`（也是冪等 key）、`asset_id FK`、`requested_by`、`state CHECK in (prepared,writing,done,needs_reconcile,failed)`、`expected_checksum`、`previous_etag NULL`、`staging_key NULL`、`created_at/finished_at`。同資產只允許一個非終態 op；過期已完成紀錄按運維策略整理。 | 部分唯一 `asset_id WHERE state IN ('prepared','writing','needs_reconcile')`；待核對查 `(state,created_at)`。這是寫入控制，不是模型版本。 |
| `common_configs` | `id`、`config_group text`、`config_key text`、`value_json jsonb`、`sort_order int DEFAULT 0`、`is_active bool DEFAULT true`、`deleted_at NULL`、`created_at/updated_at/updated_by`；`UNIQUE(config_group,config_key)`；英文穩定 key，群組與 key 建立後不可改。JSON 按群組驗證；停用與軟刪不破壞引用。 | `(config_group,sort_order,config_key) WHERE is_active AND deleted_at IS NULL`。遠端搜尋先用群組過濾、伺服器分頁；不先加全文或 trigram 索引。 |
| `robot_library_assets` | `id`、`vendor_config_id FK`、`category_config_id FK`、`model_name`、`model_number NULL`、`reference_url NULL`、`status CHECK in (draft,published,unlisted)`、`uploaded_by`、`bucket/model_key/format`、`size_bytes/checksum`、`preview_keys jsonb`、`created_at/updated_at`。`UNIQUE(bucket,model_key)`；發布前檢查兩組 config 型別及檔案，外部介紹限定允許的 HTTP(S) 連結，不由後端代抓。 | `(category_config_id,vendor_config_id,id) WHERE status='published'`，分類／廠商聯動取有已發布模型的組合；以 EXPLAIN 決定是否拆索引。 |

`common_configs` 群組例：`robot_library.vendor`、`robot_library.category`、`ui.pagination`、`ui.measurement_units`、`ui.links`。只公開核准的群組／欄位，個人、權限、密鑰、AI 執行設定不在此表。管理員可 CRUD 與恢復，刪除不硬刪；既有資產顯示原群組值，新選擇排除停用值。庫資產由後端寫入交易驗證兩個 FK 各自屬於正確且啟用群組；群組不可改，防止引用日後換語義。一般讀取依白名單過濾。預設 UI 設定可短期快取，停用與管理查詢不靠前端快取驗權。

## 4. 任務狀態分三層

`generation_jobs.phase` 只管工作流進度；最後的「待確認／已儲存／已廢棄」**從目前 execution 對應的資產狀態推導**，不再雙寫。失敗原因從 execution 取。人工重送必須在明確非占用終態下，才於同一交易結束舊執行並新增新執行、更新 current_attempt_no；沒有新任務列。

```mermaid
stateDiagram-v2
  direction LR
  [*] --> queued
  queued --> ai_running : 取得 AI 名額
  queued --> canceled : 尚未送上游
  ai_running --> collecting : 上游成功並釋放名額
  ai_running --> failed : 上游確認失敗並釋放名額
  ai_running --> canceled : 上游確認取消並釋放名額
  ai_running --> needs_reconcile : 結果不明且保留名額
  needs_reconcile --> ai_running : 已查到仍在執行
  needs_reconcile --> collecting : 查得成功並釋放名額
  needs_reconcile --> failed : 已證實終止或未建立
  needs_reconcile --> canceled : 已證實取消
  collecting --> delivered : 模型與六張圖驗證完成
  collecting --> delivery_failed : 重取耗盡或內容無效
  delivery_failed --> collecting : 重取同次結果
  failed --> queued : 同 Job 新 execution
  canceled --> queued : 同 Job 新 execution
```

```mermaid
stateDiagram-v2
  [*] --> staging : AI 結果開始收檔
  staging --> pending_review : 模型及六視角已驗證
  pending_review --> saved : 儲存或儲存並校正
  pending_review --> discarded : 廢棄結果
  saved --> saved : 同資產覆蓋或改尺寸
```

手動匯入／組裝儲存直接進 `saved`（檔案完整才可見）。AI stage 交付失敗不轉 `pending_review`；可重取同一批，與重跑 AI 分開。已儲存模型的軟刪除用 `deleted_at`，不變更 `saved`。不重跑已交付的結果來覆蓋現有模型。任務卡「生成中」可細分為上游生成／接收結果；任務中心顯示六視角後才出現「儲存並校正」和「廢棄結果」。首頁計數走同一資產查詢，不依賴目前頁碼。可見頁面只有尚有待處理工作時建議每 60 秒查狀態，回到焦點立即刷新；永不由前端驅動 AI 工作。

| 事件 | Execution 轉移／守門條件 | 原子性／使用者可見行為 |
|---|---|---|
| API 建立 | 新增 `waiting_admission`，`due_at=now`。 | 與 Job 一起提交；同 client_request_id、同內容回同一 Job。 |
| Worker 領取／送單 | `waiting_admission → submitting`；短交易先保留 slot、持久化 provider_request_id、計算 fence，提交後才呼叫 AI。 | 送單回 jobId 才進 `running`，**jobId 不是完成**。Worker 崩潰或連線結果不明先 `reconcile`，不盲目再送。 |
| AI 終態 | `running/reconcile → collecting / failed / canceled`。 | 確定終止才把 `ai_slot_released_at` 寫入且只寫一次，與進度同交易；成功先釋放、再收模型與圖。失敗不需等 MinIO 或使用者。 |
| 暫時性收檔錯誤 | 保持 `collecting`，依退避重取；耗盡為 `delivery_failed`，可人工續取同結果。 | 不發新 AI 請求，不重新占 slot。缺任何視角不提供待確認。 |
| 交付完成 | `collecting → delivered`，`staging → pending_review`。 | 同一 PG 交易更新；舊 attempt 的完成通知不能覆蓋新 execution。 |
| 使用者決策 | Job 維持 `delivered`；資產以條件更新 `pending_review → saved / discarded`。 | 同一隊同一資產對同決策重送可冪等；相反決策回業務衝突。 |
| 取消 | 排隊中未送可直接取消；上游若支援則發取消命令，收到明確終態才釋放。 | 不新增未確認的取消契約；不把本地 timeout 當作「上游已停」。 |

Worker lease/fence 是**本地短步驟的執行權**；AI slot 是**上游生成容量**。兩者不可互換。未成功領取 lease 不做 I/O；寫回必須比對 fence + 當前 attempt + 預期狀態。取消與成功競態以可驗證的上游終態及資料庫條件更新為準，不用回調抵達次序判斷。

補充 Execution 狀態映射：`waiting_admission` 只可領取送單；`submitting` 尚無權威結果，不可直接重送；`running/reconcile` 只查上游；`collecting` 只收檔；`delivery_failed` 只允許 CAS 回原 execution 的 `collecting`；`delivered/failed/canceled` 為終態，只有確定終止的 `failed/canceled` 可開新 execution。素材引用須保留到排隊、上游接受和重試時間窗結束。素材確定過期時提示重新上傳，不做無限重試。

## 5. 執行架構與並發

```mermaid
flowchart LR
  U[參賽者或管理員] -->|POST 查詢與指令| API[API containers]
  API -->|短交易| PG[(PostgreSQL)]
  W[Job Worker containers] <-->|領取 租約 與持久化名額| PG
  W -->|建立及查詢任務| AI[AI 生成服務]
  AI -->|模型加六視角| W
  W -->|驗證及歸檔| M[(Private MinIO)]
  API -->|受權讀取預覽| M
  API -->|使用者操作 同步 POST| R[Render Service]
  R -->|操作影格| API
  API -->|影格或原始六視角圖| U
```

1. 空閒 Worker 找到已到期工作就領取，處理完成立即取下一筆，不是每隔幾分鐘跑一批。首版用 PG 定期查到期工作（空閒退避，例如 1–5 秒加抖動），不需常駐通知連線；監控證明有必要再加 `LISTEN/NOTIFY` 作喚醒，PG 資料仍是唯一事實來源。
2. AI admission 交易短暫鎖定 config 列，從 PostgreSQL 計時、計算全域 active slot、穩定 Pod UID 的 per-worker slot 和窗口內已保留名額，同交易領取並配置；不能只用 `COUNT` 各自放行。`READ COMMITTED` 下先用獨立 SQL 鎖 config，再以後續 SQL 計數，不能把鎖和計數壓成同一個舊快照。工作領取使用 `FOR UPDATE SKIP LOCKED`，跨表鎖固定順序 `config → execution → job → asset`，所有多表寫入遵守相對順序。AI slot owner 一經保留不隨 lease 接手更新；不得跨網路等待持有鎖或 Session。
3. 初始值（待壓測）每 Worker 2、全域 4、全域送單 2/60 秒。這次採保守規則：不確定是否送達同樣算送單；下修已占名額不被搶回；admission 0 只停新送，不停查結果或收檔。Pod 替換靠全域名額守住孤兒執行，任何 Worker 都能接手查結果。
4. 上游一般約 2–6 分鐘，暫以 30 秒＋抖動查狀態；若正式 POST 回調契約可驗證，再切為事件喚醒＋5 分鐘備援。租約 240 秒、長的本地執行才在 30 秒更新；45 分鐘是人工對帳告警，不是釋放 AI slot 的時刻。收檔暫時錯誤最多 5 次退避重試。所有初始值皆待實驗，上游新契約沒有確認前不切正式。
5. 只為 Worker 的正常本地網路、解包與儲存的工作量設有限的 task/bytes 預算；不是持久化 Render 限額。Render 自己採部署層的並行與逾時保護，超量快速 503，實測後定值。

## 6. MinIO、資料一致性與權限

```text
robotic_workshop/workspaces/{workspace_id}/assets/{asset_id}/model.glb
robotic_workshop/workspaces/{workspace_id}/assets/{asset_id}/robot.zip
robotic_workshop/workspaces/{workspace_id}/assets/{asset_id}/assembly.json
robotic_workshop/workspaces/{workspace_id}/assets/{asset_id}/previews/{view}.png
robotic_workshop/robot_library/{vendor_slug}/{category_slug}/{id}/...
```

- 六視角的 canonical keys：`front, back, left, right, top, bottom`，座標、相機方向與圖片格式必須在 AI 契約定義；上游若送 JPEG，依驗證後的副檔名存。PG 不存短效下載 URL。缺圖只重取，既不由 Render 補圖，也不自動重送生成。
- 建立穩定 `asset_id` 再收檔，以 checksum、格式、大小、解包預算和完整性做驗證，確認檔齊才提交可見狀態。PG 與 MinIO 不是同一交易；崩潰後可按同一 key 校對重取。同 execution 的資產 ID 以唯一鍵定案；初次交付使用 create-only 寫入或等效可驗證條件。檔已存在且 checksum 相同視為重播，不同則對帳，過期 collector 不得覆寫已接受的檔。只在無有效 lease 或寫入操作且達保留期後清理。驗證物件來源（限已設定上游），避免回傳 URL 擴大存取權。
- 覆蓋只改同一 canonical key。先落短期 staging 與 write op，再以正式物件的前置條件（須在目標 MinIO 版本和 SDK 實測）執行一次覆蓋。崩潰時比對 op 識別與 checksum，決定補 PG 或待核對；不得在第一筆是否寫完未知時接收第二筆覆蓋。若目標環境無法安全防舊寫入，先關閉幾何覆蓋 feature，不能假設 PG lease 可保護 MinIO。只改尺寸不碰模型檔；覆蓋幾何後原六視角標 stale，不誤顯。
- 工作區 assets 路徑不整批加生命週期過期規則。只清已確認無使用的廢棄／失敗 staging 與完成寫入的短期 staging；正式資產軟刪除保留。組裝引用當前模型檔，不提供歷史幾何快照。Robot Library 下架不再選，新載入的舊組裝仍可讀。
- `/tasks?teamId=...`、`/models?teamId=...`、`/editor?teamId=...` 為明確隊伍定位，省略時由後端從可信官網身份取自身隊伍；無隊管理員先選隊。不信任瀏覽器提供的隊伍／角色，明確指定不存在或未授權不得回退到本人隊。一般成員不得越隊；經驗證官方 Admin 顯式選定有效隊伍可跨隊讀寫，記錄真實操作者、隊伍和動作，不得代報；API 所有資產、影像、組裝引用含隊伍範圍。`/library` 是共用。
- 瀏覽器 API 只用 `POST /api/v1/{feature}/{function}`；JSON `{code,message,data}`，圖片成功才使用原始二進位。Axios HTTP 錯誤顯示 error；HTTP 200 且非零 code 顯示後端英文 warning；受保護的模型 bytes 不交瀏覽器。跨隊快取 key 必須含作用中的隊伍；切隊取消舊請求，不將舊結果套到新頁。

## 7. SQLAlchemy、asyncpg 與 Alembic

- Runtime：SQLAlchemy 2.x `create_async_engine('postgresql+asyncpg://…')`＋`async_sessionmaker`。每個 Pod 的每個進程建立一個 engine；每個請求／每個併發 Worker task 一個 AsyncSession，交易用 `async with session.begin()`。以 Core 寫領取／admission 查詢，ORM 用於一般 CRUD；不用第二個 asyncpg pool。非同步不是無限制並發。
- 製作部署預算先假設每 Pod 1 API process、1 Worker process。建議起點：API `pool_size=4,max_overflow=1`、Worker `pool_size=2,max_overflow=0`；4 Pods 執行上限 28，若滾動升級同時多一 Pod，上限 35，再加 migration ≤1 及運維保留。實際依 `max_connections`、其他服務、Pod 數與 ASGI process 重算：`sum(replicas × processes × (pool_size + max_overflow)) + migration + dedicated + reserve`。不要把未計入的新增 Uvicorn worker 當免費。
- 開 `pool_pre_ping`，設定有界 pool wait/connect/statement/lock/idle-in-transaction timeout，環境實測取值。只在網路基礎設施確實有連線壽命時設較短 `pool_recycle`。TLS 按部署 CA 驗證；不打印 DSN。斷線時丟棄 Session，只對確認可冪等的整筆交易有限重試；若提交結果未知，以冪等 key 查證後再行動。
- 首版直接連 PG，暫不加 PgBouncer。要導入時驗證 asyncpg prepared statement / pooling 模式的相容性；Alembic 及可能的 `LISTEN` 使用明確的直連／專用連線。量測 pool wait、checkout timeout、PG 鎖等待與 Worker stuck 應早於擴大資源。
- Alembic 為唯一 schema 進版工具，部署不跑 `metadata.create_all()`。同套 SQLAlchemy metadata 寫明 constraint naming；Alembic one-shot K8s Job 使用 direct DSN + DDL role + `NullPool`，async template 在 `run_sync` 跑遷移。release 串行；罕見重複觸發用 PG advisory lock 防雙 migration。API/Worker 只做相容版本 readiness；runtime 帳號無 DDL。autogenerate 要人工 review CHECK、部分索引、種子資料及跨表 constraint；CI 跑 fresh install、舊資料升級及 `alembic check`。
- 既有儲存模型不可猜測隊伍：先做可回滾快照，依可信映射 backfill，未映射資料隔離；舊進行中任務先 drain 對帳，不複製派送。用 expand→backfill→verify→switch→contract。失敗先停新派送和 rollout、回退程式並保留相容欄位，不能把刪表 downgrade 當預設回滾。

參考：[SQLAlchemy asyncio](https://docs.sqlalchemy.org/en/20/orm/extensions/asyncio.html) · [Alembic asyncio cookbook](https://alembic.sqlalchemy.org/en/latest/cookbook.html#using-asyncio-with-alembic) · [Alembic autogenerate/check](https://alembic.sqlalchemy.org/en/latest/autogenerate.html) · [PostgreSQL SELECT locking](https://www.postgresql.org/docs/current/sql-select.html)

## 8. 分段實作、放行與回滾

文件不等於實作；以下各段須附證據。API 新 POST 上游契約、官網 SSO／隊伍映射、目標 MinIO 的安全覆蓋行為不以 stub 代替正式驗收。

| 階段 | 工作與驗收門檻 | 不通過怎麼辦 |
|---|---|---|
| 1 API Schema | Alembic baseline/expand，SQLAlchemy async 接線。測全新庫、現有資料庫 dry-run、資料映射、升級與舊版可讀；測試 schema 真跑 PG。 | 不切流量；保持舊程式可跑，不破壞舊資料。 |
| 2 API Job Worker | 領取、限流、lease/fence、送單冪等與對帳、交付判斷、收檔、監控。多進程真 PG＋MinIO 先打 stub 的逾時、回調亂序、Pod crash 和窗口競態。 | admission=0；停止新送，保留舊結果的查詢與交付。 |
| 3 Web + config | 具版本 POST、Axios、隊伍範圍、Admin 顯式跨隊讀寫、不代報、共用 CRUD、待確認 badge、六視角與決策。Chrome 測深連結、切隊、多分頁、重整和後端未授權。 | 保持舊版同入口；關閉新前端或退回上一個可相容映像。 |
| 4 Render | 清楚分開互動 POST 與 AI 交付，禁止從生成 Worker 依賴 Render。量測互動 p95、503、CPU/memory；用實際 GLB／URDF 和並發重畫。 | 保留相容接口到新上游契約驗證完成；不以增加 Render Job 補救。 |
| 5 串接放行 | 鎖定三 repo 的測試 SHA；真 PG＋MinIO＋Render＋新上游 POST＋SSO 的 staging E2E、峰值與故障恢復；校驗數據、追蹤與三 repo CI。 | 停止合併或切換；按實際失敗類型回到上一階段。 |
| 6 Git | 每個 repo 用新分支、列 30 項 code review 證據；新分支 push，再透過 PR 合入各 repo 預設分支。若遠端是 `main`，以 `main` 為準，不另造 `master`。 | 不在未驗證時 merge；不能把「無已知阻擋缺陷」說成「零 bug」。 |

### 既有版本盤點（唯讀對照，不是已落地變更）

- API `c9834e5`：`store.py` 正式路徑仍以 psycopg 按次開線並按需建 `projects`，不是 Alembic／asyncpg。Expand 階段先核對現有 `projects(id,body)`，由遷移接管；不得直接對未驗證 schema 執行 `stamp`，也不得讓新 Runtime 繼續執行 DDL。`generation.py` 的基本資料接收會經過 `assets.py`，其中 URDF 轉換、rig、inspect 都可能使用 Render；生成流程也呼叫 `preview-six` 和 ISO。**不能只移除六張圖請求**：新交付要在 Render 停用時仍能收檔、檢視六視角、儲存。編輯器首次開啟才做互動所需的 Render 準備；若安全格式驗證必須提前，應在本地隔離執行，不能偷偷回落 Render。
- Frontend `5930dc5`：現行頁仍呼叫同步 Job，任務縮圖預設 ISO；新流程改用上游的 `front`，重用現有六視角元件。隊伍切換要一併清理草稿、預覽與任務請求；既有 POST/Axios 與 Worker patch 的重疊需要先整合。
- Render `a34243f`：已具每進程 HTTP 在途上限；遷移只調整路由、probes、互動驗收，不建 PG 任務。場景既有引用凍住模型版本，遷移不可直接刪舊引用：先驗證可解析的資產對照並檢查同一舊組裝若曾引用同資產不同幾何是否會改變結果；不能保真的資料先隔離，不靜默換成新檔。

### 後續獨立功能：GLB 裁切與實體挖孔

等上述三倉整合驗收後才開新 feature 分支。只先支援 Image/Video to CAD 的 GLB，不把 URDF 帶進第一版。編輯器用一個「裁切」入口，明確區隔「移除表面」與「挖孔（寬、高、深）」；先有預覽，可取消或套用。失敗保留原檔。實體挖孔須驗證閉合網格，測材質、UV、孔底、模型面數與記憶體；不能用過往的合成 PoC 代替真實機台驗收。流程測試包括：首次使用能找到入口、可理解兩種操作、可退出，窄視窗及鍵盤操作不阻塞。通過端到端驗收才提交功能分支。

## 9. 30 項設計審查與實作驗收清單

以下是 30 個不同設計情境及對應的驗收條件，不代表 runtime 已過，也不能以重讀文件代替測試。

| # | 設計審查結論／實作驗收 |
|---:|---|
| 01 | 不同賽事相同隊號無碰撞：用複合鍵做 seed 測試。 |
| 02 | 無 teamId 自動用自身隊伍；無隊的管理員先選隊。 |
| 03 | 有 teamId 而未授權時拒絕，不能 fallback 或洩漏模型存在。 |
| 04 | 通過官方驗權的管理員可顯式跨隊讀寫；復賽報名僅本人有效隊員資格，不能代報。 |
| 05 | 切隊後舊請求／舊快取不能覆蓋新隊畫面。 |
| 06 | DB 及服務均阻擋 Execution 與資產跨 workspace 引用。 |
| 07 | 組裝不接受他隊私有資產，測試正常共用庫及既有下架／軟刪引用。 |
| 08 | 同一 Job 雙擊提交只建一筆；同 key 不同 payload 回衝突。 |
| 09 | 手動重試不新增任務卡；舊 attempt 遲到不可覆蓋目前結果。 |
| 10 | 四多進程 Worker 同時競搶，不超 per-worker 與全域 cap。 |
| 11 | admission 2/60 秒真為全域，DB clock 計時；降 cap/暫停不搶走名額。 |
| 12 | 首次上游 ack 不是完成，不得釋放 AI slot。 |
| 13 | 確定上游終止即釋放；MinIO 慢或待使用者不占 AI slot。 |
| 14 | 模擬上游已接收但回應丟失，不釋放也不盲送重複任務。 |
| 15 | 過期 Worker／替換 Pod／舊 fence 的寫入被拒；新 Worker 可接手對帳。 |
| 16 | 本地取消與上游完成競態不重複釋放／不錯標取消。 |
| 17 | 回調未驗證不用；新契約就緒後測重送、亂序及備援查詢。 |
| 18 | 驗證六個視角名稱、唯一性、資料格式與限制；方向契約用已知的不對稱模型驗證，不靠檔名猜圖片方向。 |
| 19 | 收檔中斷可續取同結果；不重跑 AI，也不調 Render。 |
| 20 | 收檔完與狀態更新的故障可補償，不出現半可見資產。 |
| 21 | 雙人同時點儲存／廢棄只有一個結果；重送同指令冪等。 |
| 22 | 同資產覆蓋防舊寫、checksum 核對、尺寸更新不重寫、不建版本。 |
| 23 | 過期清理只影響未使用資料；軟刪後 PG、MinIO、既有組裝保留。 |
| 24 | 共用 config CRUD、軟刪與恢復、重複鍵、錯群組 FK、讀取白名單。 |
| 25 | Robot Library 管理員上傳、下架、分面分頁與舊模型引用。 |
| 26 | runtime、Worker 與滾動併發在 PG 連線預算內；重啟 PG 可恢復。 |
| 27 | SQLAlchemy session 不共享且不跨上游 I/O；確認 pool timeout 不擴增請求。 |
| 28 | Alembic fresh/upgrade/回滾演練、未映射資料隔離、重複 migration 互斥。 |
| 29 | 全程 POST、Axios 錯誤分類、成功 binary 以及私有模型不外傳。 |
| 30 | 真三服務 staging 相容性、並發壓測、主分支保護、監控／回滾均有可查證結果。 |
