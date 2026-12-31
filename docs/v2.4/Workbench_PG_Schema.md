# Robotic 3D Workbench — PostgreSQL DB Schema 獨立設計規格

**2026-12-31（0026 共用環境元件分類及實例尺寸）｜0014 基線與現行增量設計；未於公司環境執行。**
資料庫 `robotic-3d-workbench`，schema `workbench`。基準：API `feat/workbench-20261227-ap-prefix-rbac` @ `aa26f5f56ffc50f38a67a4a095d65e87556ba270`，Alembic 0013。原 11 表 245 欄是歷史 migration 靜態清點，非正式資料庫查詢；目標 **10 表 135 欄**（含 generated、3 個 audit 欄），少 110 欄、約 44.9%。數字不是效能實測，也不是為減欄犧牲安全。

本稿取代全部先前提案。維持 Image2CAD、Text2CAD 已約定的 V2.4 API（完整 schema、routes、bucket/key、requestId/dispatchId/executionId、claim 和 callback）不變。Workbench 自有 API、SQLAlchemy model、前端和 worker 的內部欄位須同步。不得操作公司電腦、正式 DB；實施經測試後按已約定日期分支交付。

## 1. 十張表與最終責任

| 表 | 現行欄位數 | 目標欄位數 | 責任 |
|---|---:|---:|---|
| `team_workspaces` | 8 | 7 | 隊伍與成員；官網 ID 為唯一主鍵 |
| `user_roles` | 5 | 6 | 平台管理員；無記錄即普通使用者 |
| `generation_jobs` | 17 | 13 | 一次使用者提交的生成需求與輸入 |
| `job_execute_log` | 38 | 26 | 一次正式生成執行；自動重派仍同一筆 |
| `job_runtime_config` | 27 | 16 | 三個 scope 的動態生成額度 |
| `assets` | 45 | 18 | 使用者模型／組裝，只有最新已保存內容（含邏輯刪除保留） |
| `team_assets` | 0 | 5 | 隊伍與資產關聯；現在一資產僅一隊 |
| `file_ops` | 27 | 16 | 已提交的檔案寫入／清理工作；不保存草稿 |
| `robot_library_assets` | 39 | 18 | 共享機器人及 Fab 環境元件庫；與使用者資產隔離 |
| `common_configs` | 15 | 10 | 通用字典與可調整政策；配置項為資料列 |
| prompt_check_conversations | 12 | 0 | 前端歷史與通過判斷，不落 PG |
| surface_cut_intents | 12 | 0 | stateless preview；正式保存時查 revision 並重新執行 |
| **總計** | **245** | **135** | **11 → 10 表** |

原 asset_write_ops 改名統一為 file_ops。未新增 grant、roster、文件逐檔、草稿、版本、assembly_items、GC 日誌、dispatch log、逾時表。job_execute_log 保留為 durable 執行控制資料，不是 console log。

## 2. Mermaid ERD（完整實體與欄位）

```mermaid
erDiagram
  TEAM_WORKSPACES ||--o{ GENERATION_JOBS : "提交"
  GENERATION_JOBS ||--o{ JOB_EXECUTE_LOG : "正式執行"
  JOB_EXECUTE_LOG ||--o| ASSETS : "產出"
  TEAM_WORKSPACES ||--o{ TEAM_ASSETS : "擁有"
  ASSETS ||--|| TEAM_ASSETS : "目前單一隊伍"
  COMMON_CONFIGS ||--o{ ROBOT_LIBRARY_ASSETS : "廠商字典"
  COMMON_CONFIGS ||--o{ ROBOT_LIBRARY_ASSETS : "分類字典"
  ASSETS ||..o{ FILE_OPS : "依 target_type"
  ROBOT_LIBRARY_ASSETS ||..o{ FILE_OPS : "依 target_type"
  GENERATION_JOBS ||..o{ FILE_OPS : "job_input"
  JOB_EXECUTE_LOG ||..o{ FILE_OPS : "job_output"
  JOB_RUNTIME_CONFIG {
    text scope PK
    integer max_active
    integer worker_max_active
    boolean admission_open
    timestamptz cooldown_until
    timestamptz created_at
    timestamptz updated_at
    text updated_by
    integer delivery_timeout_seconds
    integer reconcile_grace_seconds
    integer busy_alert_seconds
    integer busy_cooldown_seconds
    integer generation_timeout_seconds
    integer max_dispatch_retries
    integer dispatch_retry_base_seconds
    integer dispatch_retry_max_seconds
  }
  USER_ROLES {
    text nt PK
    text role
    smallint priority
    timestamptz created_at
    timestamptz updated_at
    text updated_by
  }
  TEAM_WORKSPACES {
    text team_id PK
    text team_name
    jsonb members
    boolean read_only
    timestamptz created_at
    timestamptz updated_at
    text updated_by
  }
  GENERATION_JOBS {
    uuid id PK
    text team_id FK
    uuid request_id
    text request_fingerprint
    text source_type
    text name
    jsonb input_payload
    text input_state
    text created_by
    timestamptz created_at
    timestamptz updated_at
    text updated_by
    boolean is_deleted
  }
  JOB_EXECUTE_LOG {
    uuid id PK
    uuid job_id FK
    integer attempt_no
    text created_by
    text state
    text error_code
    text error_message
    timestamptz due_at
    uuid lease_token
    timestamptz lease_until
    uuid admission_worker_id
    timestamptz admitted_at
    timestamptz released_at
    uuid dispatch_id
    timestamptz dispatch_deadline
    uuid execution_id
    timestamptz claimed_at
    integer dispatch_retry_count
    timestamptz busy_since
    timestamptz last_busy_at
    text execute_fingerprint
    jsonb callback_receipt
    jsonb reserved_output_keys
    timestamptz created_at
    timestamptz updated_at
    text updated_by
  }
  ASSETS {
    uuid id PK
    uuid attempt_id FK
    text name
    text source
    text kind
    text format
    text bucket
    jsonb file_manifest
    jsonb source_material
    jsonb model_properties
    text state
    boolean is_deleted
    boolean is_competition_registered
    bigint revision
    text created_by
    timestamptz created_at
    timestamptz updated_at
    text updated_by
  }
  TEAM_ASSETS {
    text team_id PK
    uuid asset_id PK
    timestamptz created_at
    timestamptz updated_at
    text updated_by
  }
  FILE_OPS {
    uuid id PK
    text target_type
    uuid target_id
    uuid request_id
    text requested_by
    text request_fingerprint
    bigint expected_revision
    text state
    text bucket
    text candidate_prefix
    jsonb cleanup_keys
    text error_code
    text error_message
    timestamptz created_at
    timestamptz updated_at
    text updated_by
  }
  ROBOT_LIBRARY_ASSETS {
    uuid id PK
    uuid vendor_id FK
    uuid category_id FK
    text vendor_group
    text category_group
    text name
    text format
    text reference_url
    text bucket
    jsonb file_manifest
    text status
    boolean is_deleted
    bigint revision
    text created_by
    timestamptz created_at
    timestamptz updated_at
    text updated_by
    text asset_type
  }
  COMMON_CONFIGS {
    uuid id PK
    text config_group
    text config_key
    jsonb config_value
    integer sort_order
    boolean is_active
    timestamptz created_at
    timestamptz updated_at
    text updated_by
    text remark
  }
```
實線：實體 FK（資產/隊伍唯一 owner）；虛線：file_ops 多型對象，由交易檢查存在與授權。作業資料保留期間不得硬刪其 target，除非經確認的全關聯清理。runtime 與 role 是政策查詢，不是假 FK。新資產 staging 與 team_assets 同一交易建立。

## 3. 完整 data dictionary

所有表預設 `created_at, updated_at, updated_by`，只有建立者有獨立業務含義才另留 created_by/requested_by。時間 timestamptz、UTC instant、API 顯示轉當地語系。未標 NULL 的業務欄位均 NOT NULL；JSON schema、enum、length limit 要按既有契約嚴格驗證。欄位、表、允許值、單位、NULL、預設語義要在 Alembic 落實成 PostgreSQL COMMENT ON TABLE/COLUMN，加上實際 CHECK、FK、UNIQUE，不只文檔。以下標註 CHECK 的集合以說明列為準。DB 不儲存 SSO token、API key。系統更新用 service actor。

**欄位必填定義：**「是」表示 DB NOT NULL，含有 DEFAULT 的欄位；不代表前端要求用戶輸入。 「否」表示 DB 可空，但某些狀態下有必要的業務條件；「系統產生」為 generated column，應用程式不可直接提供。示例全部虛構，僅表現格式，單欄示例不是一整筆可同時 INSERT 的資料。UUID、SHA256、時間及 MinIO 位址均為示例；`@J1` 等指下方完整 JSON 示例，不是字串寫入 DB。實體 PK/FK/CHECK/UNIQUE、條件性完整性和 COMMENT metadata 需落實在新 Alembic migration。

### 3.1 team_workspaces（7 欄） — 隊伍與資格

每列一個官網隊伍；匯入有效成員名單並控制唯讀。主鍵使用官網 team ID，不另建 workspace UUID。

| 欄位 | PostgreSQL 型別／約束 | 必填（DB） | 簡短說明 | 單欄示例 | 必要性／命名審查 |
|---|---|:---:|---|---|---|
| `team_id` | text PK | 是 | 官網原始唯一 ID；不再建立 workspace UUID | `T001` | 唯一外部識別；避免重複 workspace ID |
| `team_name` | text | 是 | 隊伍名稱 | `Team Alpha` | 列表與切換顯示 |
| `members` | jsonb | 是 | [{nt,username}]；小型整組匯入名單，NT 正規化且去重 | `[{"nt":"user01","username":"王小明"},{"nt":"user02","username":"陳小華"}]` | 成員授權資料，現況整組匯入 |
| `read_only` | boolean DEFAULT false | 是 | 普通成員唯讀，管理員例外 | `false` | 隊伍可寫的唯一權威旗標 |
| `created_at` | timestamptz DEFAULT now() | 是 | 建立時間，UTC instant | `2026-12-28T00:00:00+00:00` | 建立時間；不與狀態變更時間混用 |
| `updated_at` | timestamptz DEFAULT now() | 是 | 應用業務或執行狀態最近更新；GC 純技術清理不刷新 | `2026-12-28T00:00:00+00:00` | 最後業務/執行轉移；刪除稽核及 GC 選取依據 |
| `updated_by` | text | 是 | 實際更新 NT 或 service actor | `user01` | 最後實際更新 actor；保留更新人稽核 |

### 3.2 user_roles（6 欄） — 管理員權限

每列一個平台管理員。角色名稱 role 固定為 admin；priority=0 為超級管理員、1 為普通管理員。兩欄同時核對；一般使用者無記錄。

| 欄位 | PostgreSQL 型別／約束 | 必填（DB） | 簡短說明 | 單欄示例 | 必要性／命名審查 |
|---|---|:---:|---|---|---|
| `nt` | text PK | 是 | SSO NT，canonical | `admin01` | SSO 主體、角色查詢鍵 |
| `role` | text CHECK (role='admin') | 是 | 角色名稱；無列即普通使用者 | `admin` | 角色與權限優先值分離，避免數字角色名稱 |
| `priority` | smallint CHECK (0,1) | 是 | 0 超級管理員；1 普通管理員；必須與 role=admin 同時核對 | `0` | 管理權限層級 |
| `created_at` | timestamptz DEFAULT now() | 是 | 建立時間，UTC instant | `2026-12-28T00:00:00+00:00` | 建立時間；不與狀態變更時間混用 |
| `updated_at` | timestamptz DEFAULT now() | 是 | 應用業務或執行狀態最近更新；GC 純技術清理不刷新 | `2026-12-28T00:00:00+00:00` | 最後業務/執行轉移；刪除稽核及 GC 選取依據 |
| `updated_by` | text | 是 | 實際更新 NT 或 service actor | `user01` | 最後實際更新 actor；保留更新人稽核 |

### 3.3 generation_jobs（13 欄） — 生成任務

每列為一次使用者發起的生成需求；保存原始業務名稱、隊伍與最終輸入。一個 Job 可以多次正式執行。

| 欄位 | PostgreSQL 型別／約束 | 必填（DB） | 簡短說明 | 單欄示例 | 必要性／命名審查 |
|---|---|:---:|---|---|---|
| `id` | uuid PK | 是 | Job 識別，與瀏覽器 requestId 不同 | `00000000-0000-4000-8000-000000000001` | 穩定業務 ID，多次正式執行共同 FK |
| `team_id` | text FK | 是 | team_workspaces.team_id | `T001` | Job 安全邊界及查詢索引 |
| `request_id` | uuid | 是 | 前端邏輯提交 UUID；同一重試沿用 | `00000000-0000-4000-8000-000000000002` | FE 同一提交重送去重，不是 Job PK |
| `request_fingerprint` | text | 是 | 後端計算初次提交 canonical 內容指紋；前端不計算，防同 ID 不同輸入 | `aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa` | 同 UUID 異內容拒絕，輸入尚未完成時也有證據 |
| `source_type` | text CHECK | 是 | image / video / text | `image` | Image/Video 與 Text 路由、限流、查詢 |
| `name` | text | 是 | SINGLE- 模型名稱；正規化名稱查重 | `SINGLE-fixture` | 生成時保留名稱；後續模型可另行命名 |
| `input_payload` | jsonb | 是 | image/video 對應 bucket/mediaKey/selectionKey 及既定校驗 metadata；text 只存最終 prompt | @J1 / @J2 | 重試所需不可變輸入；非對話歷史 |
| `input_state` | text CHECK | 是 | pending / ready / deleting / deleted；不把上傳失敗另複製一個欄位，從 file_ops 查 | `ready` | 控制上傳完成、清理及可否重試，不能從 attempt 成敗推導 |
| `created_by` | text | 是 | 原始提交者 NT | `user01` | 原始提交者與最新修改人不同 |
| `created_at` | timestamptz DEFAULT now() | 是 | 建立時間，UTC instant | `2026-12-28T00:00:00+00:00` | 建立時間；不與狀態變更時間混用 |
| `updated_at` | timestamptz DEFAULT now() | 是 | 應用業務或執行狀態最近更新；GC 純技術清理不刷新 | `2026-12-28T00:00:00+00:00` | 最後業務/執行轉移；刪除稽核及 GC 選取依據 |
| `updated_by` | text | 是 | 實際更新 NT 或 service actor | `user01` | 最後實際更新 actor；保留更新人稽核 |
| `is_deleted` | boolean DEFAULT false | 是 | 終態任務由使用者刪除後不再顯示或重試 | `false` | 保留 request/attempt、回調防重及精確 GC 身份；不等於資產物理刪除 |

### 3.4 job_execute_log（26 欄） — 執行記錄及調度

每列是一次正式 attempt。Worker Busy/未授權重派不增列；人工重新生成才增列。同時負責派送權、配額、狀態及回調去重。

| 欄位 | PostgreSQL 型別／約束 | 必填（DB） | 簡短說明 | 單欄示例 | 必要性／命名審查 |
|---|---|:---:|---|---|---|
| `id` | uuid PK | 是 | AI requestId；首次後端 UUID，人工重試使用該次前端命令 UUID；scope 檢查 | `00000000-0000-4000-8000-000000000003` | 對外 requestId 與本地 attempt 主鍵合一 |
| `job_id` | uuid FK | 是 | generation_jobs.id；隊伍沿此關聯取得 | `00000000-0000-4000-8000-000000000001` | 關聯來源、權限、名稱，不另複製 team_id |
| `attempt_no` | integer >= 1 | 是 | 同一 Job 第幾次正式執行；不設累計上限 | `1` | 正式人工 retry 次序，不用掃描計數 |
| `created_by` | text | 是 | 該次正式執行的原始提交／人工重試者 | `user01` | 本次執行發起人，可能不同於 Job 建立人 |
| `state` | text CHECK | 是 | queued / dispatching / running / verifying / succeeded / failed | `running` | 六態為內部調度權威 |
| `error_code` | text NULL | 否 | 已知業務失敗代碼；非 GC 錯誤 | `DELIVERY_INVALID` | 機器可判斷與分流，不能由文字安全推導 |
| `error_message` | text NULL | 否 | 使用者可見失敗原因，英文；限長 | `Generated files are invalid.` | 人可讀英文提示，不能由 error code 全面推導 |
| `due_at` | timestamptz NULL | 否 | 下次可派送或核對；首次 now，終態 NULL | `2026-12-28T00:15:00+00:00` | 退避和異常對帳同一排程索引；非 deadline |
| `lease_token` | uuid NULL | 否 | 每次 Worker 領取或接管時 uuid4()；同 Worker 重領亦不同，防舊操作寫入 | `00000000-0000-4000-8000-000000000009` | 單次認領 CAS，非 Worker ID；舊 token 作廢 |
| `lease_until` | timestamptz NULL | 否 | PG clock + 240 秒，heartbeat 30 秒續租；只保護本平台操作，不代表 AI 停止 | `2026-12-28T00:04:00+00:00` | 本地工作恢復時間，不代表 AI 停止 |
| `admission_worker_id` | uuid NULL | 否 | Worker 程序啟動時 uuid4()，以程序實例計算 quota；與領取 token 不同 | `00000000-0000-4000-8000-000000000010` | 並發名額歸屬；改為 UUID 型別，命名含 _id 表識別 |
| `admitted_at` | timestamptz NULL | 否 | 取得生成額度時間 | `2026-12-28T00:00:00+00:00` | 原子占用生成額度的時間證據 |
| `released_at` | timestamptz NULL | 否 | AI 真正釋放生成資源時填值；不能以 HTTP 接受代替 | `2026-12-28T00:06:00+00:00` | 真正釋放時間；不能由 running/verifying state 推斷 |
| `dispatch_id` | uuid NULL | 否 | 每次新 dispatch epoch；既有 V2.4 欄位 | `00000000-0000-4000-8000-000000000011` | 目前派送 epoch，舊分發不可 claim |
| `dispatch_deadline` | timestamptz NULL | 否 | 派送時 PG clock + 45 秒；只限制尚未授權的新 claim，並非整個任務到期日 | `2026-12-28T00:00:45+00:00` | 未授權 epoch 撤銷窗口，不等於 lease |
| `execution_id` | uuid NULL | 否 | AI 端 uuid4() 生成真正獲准執行的實例 ID；claim 確認後不可任意換 | `00000000-0000-4000-8000-000000000012` | AI 授權實例 ID，與派送 ID 不同 |
| `claimed_at` | timestamptz NULL | 否 | AI claim 時間；判斷失聯及近期待執行占用 | `2026-12-28T00:00:03+00:00` | 成功授權、失聯對帳和近期 grant 判斷 |
| `dispatch_retry_count` | integer DEFAULT 0 | 是 | 自動重派次數；達 max_dispatch_retries 後失敗，不是正式 attempt_no | `2` | 退避重派次數；不混正式 attempt_no |
| `busy_since` | timestamptz NULL | 否 | 連續 Busy 的第一時間，判斷是否開來源冷卻 | `2026-12-28T00:00:01+00:00` | 連續 Busy 時長；超觀察窗重置 |
| `last_busy_at` | timestamptz NULL | 否 | 上次 Busy，判斷是否同一連續區間 | `2026-12-28T00:03:01+00:00` | 近期跨 Job Busy 證據；不同於起始時間 |
| `execute_fingerprint` | text NULL | 否 | 既有 provider claim requestSha256；發送前持久化，獨立於前端 fingerprint | `bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb` | 外部 claim requestSha256 比對，非前端 fingerprint |
| `callback_receipt` | jsonb DEFAULT '{}' | 是 | 有限事件 digest、ack、權威終態 payload；防重／晚到，清理標記；不保存完整請求歷史 | @J3 | 回調摘要、ACK、終態證據，防重及對帳 |
| `reserved_output_keys` | jsonb NULL | 否 | 預先分配 bucket/modelKey/views/receiptKey → 允許寫入的儲存位置，未驗證非 manifest；不改 V2.4 output wire schema | @J4 | 預留可寫 key，尚未驗證，不能替代真實 manifest |
| `created_at` | timestamptz DEFAULT now() | 是 | 建立時間，UTC instant | `2026-12-28T00:00:00+00:00` | 建立時間；不與狀態變更時間混用 |
| `updated_at` | timestamptz DEFAULT now() | 是 | 應用業務或執行狀態最近更新；GC 純技術清理不刷新 | `2026-12-28T00:00:00+00:00` | 最後業務/執行轉移；刪除稽核及 GC 選取依據 |
| `updated_by` | text | 是 | 實際更新 NT 或 service actor | `user01` | 最後實際更新 actor；保留更新人稽核 |

### 3.5 job_runtime_config（16 欄） — 生成併發配置

每列是一個 scope，global、image_video、text。可即時調整並發、正式生成超時、退避、重派及暫停派送。

| 欄位 | PostgreSQL 型別／約束 | 必填（DB） | 簡短說明 | 單欄示例 | 必要性／命名審查 |
|---|---|:---:|---|---|---|
| `scope` | text PK CHECK | 是 | global / image_video / text | `image_video` | global/image_video/text 的唯一設定鍵 |
| `max_active` | integer >= 0 | 是 | 該 scope 最大同時 AI 執行數；0 停派 | `4` | 全域／來源同時執行數限額 |
| `worker_max_active` | integer NULL | 否 | Image Worker 本地上限；global/text 不適用則 NULL | `1` | Image Worker 自身配額；Text/全域不需 |
| `admission_open` | boolean DEFAULT true | 是 | 暫停新派送且保留原設定上限，與 max_active=0 的容量設置分開 | `true` | 維運停派而保留容量配置，非重複 flag |
| `cooldown_until` | timestamptz NULL | 否 | 連續 Busy 後來源冷卻時間；不代表任務失敗 | `2026-12-28T00:06:00+00:00` | 跨 Pod 持久 Busy 冷卻，不可用單次 due_at 代替 |
| `created_at` | timestamptz DEFAULT now() | 是 | 建立時間，UTC instant | `2026-12-28T00:00:00+00:00` | 建立時間；不與狀態變更時間混用 |
| `updated_at` | timestamptz DEFAULT now() | 是 | 應用業務或執行狀態最近更新；GC 純技術清理不刷新 | `2026-12-28T00:00:00+00:00` | 最後業務/執行轉移；刪除稽核及 GC 選取依據 |
| `updated_by` | text | 是 | 實際更新 NT 或 service actor | `user01` | 最後實際更新 actor；保留更新人稽核 |
| `delivery_timeout_seconds` | integer NULL | 否 | global；交付與驗證預算；1–3600 秒 | `120` | 同一 scope 單列維護；不重複 common config |
| `reconcile_grace_seconds` | integer NULL | 否 | global；最後對帳寬限；1–300 秒 | `60` | 同一 scope 單列維護；不重複 common config |
| `busy_alert_seconds` | integer NULL | 否 | global；持續 BUSY 告警窗口；1–86400 秒 | `300` | 同一 scope 單列維護；不重複 common config |
| `busy_cooldown_seconds` | integer NULL | 否 | global；忙碌來源停派時長；1–86400 秒 | `60` | 同一 scope 單列維護；不重複 common config |
| `generation_timeout_seconds` | integer NULL | 否 | image_video / text；claim 起算生成截止；1–3600 秒 | `600 / 1800` | 同一 scope 單列維護；不重複 common config |
| `max_dispatch_retries` | integer NULL | 否 | image_video / text；未授權重派上限，首派不計；0–10 | `3 / 1` | 同一 scope 單列維護；不重複 common config |
| `dispatch_retry_base_seconds` | integer NULL | 否 | image_video / text；線性退避基數；1–86400 秒 | `30 / 60` | 同一 scope 單列維護；不重複 common config |
| `dispatch_retry_max_seconds` | integer NULL | 否 | image_video / text；退避上限且不得低於基數；1–86400 秒 | `90 / 60` | 同一 scope 單列維護；不重複 common config |

其他 scope 為 NULL；缺失、舊停用及不合法設定與既有 fail-closed 規則相同。舊 job_policy 政策資料列移除；PromptCheck 與互動退避非正式 Job，移入 workbench_policy。新 claim 取快照，既有授權時限不因修改而變動。維護、廣義公開字典仍屬 common_configs。現行 10 表 / 135 欄，無新增資料表。

### 3.6 assets（18 欄） — 隊伍模型及組裝

每列是一個使用者資產或組裝；保存最新完整資料、邏輯刪除標記與官網參賽凍結。未提交的預覽不建立草稿。

| 欄位 | PostgreSQL 型別／約束 | 必填（DB） | 簡短說明 | 單欄示例 | 必要性／命名審查 |
|---|---|:---:|---|---|---|
| `id` | uuid PK | 是 | 資產識別 | `00000000-0000-4000-8000-000000000004` | 穩定資產識別 |
| `attempt_id` | uuid NULL UNIQUE FK | 否 | AI 產出來源 job_execute_log.id；upload/assembly 可空 | `00000000-0000-4000-8000-000000000003` | 唯一 AI 產出關聯， upload/assembly 不適用 |
| `name` | text | 是 | 模型／組裝名稱；隊伍內唯一有效名稱 | `SINGLE-fixture` | 搜尋、顯示、隊伍有效名稱查重 |
| `source` | text CHECK | 是 | ai / upload / assembly | `ai` | 來源決定業務操作；不等同組裝 kind |
| `kind` | text CHECK | 是 | single / assembly | `single` | single/assembly 決定編輯與參賽能力 |
| `format` | text CHECK | 是 | 沿用 glb / urdf / zip / 7z / assembly_json 及既有規則 | `glb` | 載入器路由與驗證／查詢，不靠副檔名猜內容 |
| `bucket` | text | 是 | MinIO bucket，與 key 分存 | `workbench-models` | 與 key 分存符合上游協議及 object lookup |
| `file_manifest` | jsonb NULL | 否 | 已驗證模型、視角、依賴、extras 的精確 object key；staging 可空 | @J5 | 唯一已確認完整 MinIO 內容指標 |
| `source_material` | jsonb NULL CHECK | 否 | AI 最終 prompt 或有序圖片/配對 mask descriptors（Image／Video）；匯入／組裝及歷史缺來源可空 | @J5A | 原始來源獨立於可覆寫模型 manifest；只存最終配對 mask descriptor，不存整段影片、未確認 mask、對話歷史；無新表 |
| `model_properties` | jsonb DEFAULT '{}' | 是 | 同一模型的 dimensionsMm/baseDimensionsMm、scaleXYZ、jointPreset、rig 等既有 typed metadata；同交易保存 | @J6 | 載入與保存所需模型 aggregate，合併原三欄 |
| `state` | text CHECK | 是 | staging / pending_review / saved / discarded；staging 不是編輯草稿 | `saved` | 建立／審閱／已儲存／未採用的業務生命週期 |
| `is_deleted` | boolean NOT NULL DEFAULT false | 是 | 已保存資產的獨立邏輯刪除旗標；保留 state、完整 manifest、關聯與全部檔案，暫無 purge | `false` | 頁面邏輯刪除，與業務狀態正交且不得 purge |
| `is_competition_registered` | boolean DEFAULT false | 是 | 預設 false；僅 saved assembly 在官網確認正式報名成功才設 true；凍結作品；不等於已保存 | `false` | 權威官網確認的作品凍結，不是 saved 狀態 |
| `revision` | bigint DEFAULT 0 | 是 | CAS token，非使用者版本歷史 | `2` | 多人保存 CAS；時間戳不足以穩定充當 revision |
| `created_by` | text | 是 | 模型建立者 | `user01` | 資產創建者，非最後修改人 |
| `created_at` | timestamptz DEFAULT now() | 是 | 建立時間，UTC instant | `2026-12-28T00:00:00+00:00` | 建立時間；不與狀態變更時間混用 |
| `updated_at` | timestamptz DEFAULT now() | 是 | 應用業務或執行狀態最近更新；GC 純技術清理不刷新 | `2026-12-28T00:00:00+00:00` | 最後業務/執行轉移；刪除稽核及 GC 選取依據 |
| `updated_by` | text | 是 | 實際更新 NT 或 service actor | `user01` | 最後實際更新 actor；保留更新人稽核 |

### 3.7 team_assets（5 欄） — 隊伍資產關聯

每列是一個隊伍—資產歸屬。現況一資產僅一隊，為未來確定的共享需求保留關聯方式，不預建共享權限。

| 欄位 | PostgreSQL 型別／約束 | 必填（DB） | 簡短說明 | 單欄示例 | 必要性／命名審查 |
|---|---|:---:|---|---|---|
| `team_id` | text PK FK | 是 | team_workspaces.team_id | `T001` | 隊伍關聯端 |
| `asset_id` | uuid PK FK UNIQUE | 是 | assets.id；複合主鍵及 UNIQUE(asset_id) 保持一對多 | `00000000-0000-4000-8000-000000000004` | 資產關聯端，目前 UNIQUE 限制單 owner |
| `created_at` | timestamptz DEFAULT now() | 是 | 建立時間，UTC instant | `2026-12-28T00:00:00+00:00` | 建立時間；不與狀態變更時間混用 |
| `updated_at` | timestamptz DEFAULT now() | 是 | 應用業務或執行狀態最近更新；GC 純技術清理不刷新 | `2026-12-28T00:00:00+00:00` | 最後業務/執行轉移；刪除稽核及 GC 選取依據 |
| `updated_by` | text | 是 | 實際更新 NT 或 service actor | `user01` | 最後實際更新 actor；保留更新人稽核 |

### 3.8 file_ops（16 欄） — 檔案寫入及清理作業

每列是已明確提交的寫檔命令／衍生的精確待清理作業，保障多檔原子保存與每日 GC。不保存永久模型版本或 GC console log。

| 欄位 | PostgreSQL 型別／約束 | 必填（DB） | 簡短說明 | 單欄示例 | 必要性／命名審查 |
|---|---|:---:|---|---|---|
| `id` | uuid PK | 是 | 檔案作業識別 | `00000000-0000-4000-8000-000000000008` | 持久作業 ID、候選路徑關聯 |
| `target_type` | text CHECK | 是 | asset / library_asset / job_input / job_output；最後一類指生成輸出 attempt 的清理責任，不是額外表 | `asset` | 多型對象類型，取代多個可空 FK |
| `target_id` | uuid | 是 | 依 target_type 指向相應 ID；服務在同交易檢查對象存在與權限 | `00000000-0000-4000-8000-000000000004` | 多型對象 ID，與 target_type 合用 |
| `request_id` | uuid NULL | 否 | 使用者明確點擊上傳/保存 UUID；job 衍生作業沿用 Job/attempt 的唯一身份，避免重複存 | `00000000-0000-4000-8000-000000000013` | 資產命令重送識別，衍生 job 作業不重複 |
| `requested_by` | text | 是 | 提交此作業者；背景工作用 service actor | `user01` | 命令原始請求人，防重及授權，非更新人 |
| `request_fingerprint` | text NULL | 否 | 僅資產上傳/保存的命令內容指紋；job 衍生作業不重複 | `aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa` | 相同 UUID 異內容拒絕，Job 衍生作業不重複 |
| `expected_revision` | bigint NULL | 否 | 覆寫時預期 revision；首次 create 或純 GC 用 NULL | `2` | 覆寫 CAS 前置條件，create/純 GC 不需 |
| `state` | text CHECK | 是 | writing / committed / failed；committed 代表檔案指標與 DB commit，不等於公開發布 | `committed` | 已提交寫入的生命週期，非資產發布狀態 |
| `bucket` | text | 是 | 實際 MinIO bucket，不改 provider 契約 | `workbench-models` | 實際候選／待刪檔案 bucket；不猜 owner 目前 bucket |
| `candidate_prefix` | text NULL | 否 | 本次候選檔案不可重用的路徑／fence；純 GC 無候選 | `robotic_workshop/T001/assets/00000000-0000-4000-8000-000000000004/candidate/00000000-0000-4000-8000-000000000008/` | 物理嘗試唯一命名與 stale writer fence |
| `cleanup_keys` | jsonb DEFAULT '[]' | 是 | 精確 object keys；不是 recursive prefix，一次性待清理集合 | `["robotic_workshop/T001/assets/00000000-0000-4000-8000-000000000004/candidate/00000000-0000-4000-8000-000000000014/model.glb"]` | 精確退休 keys，避免掃全 bucket，清完逐項移除 |
| `error_code` | text NULL | 否 | 檔案業務作業失敗代碼，不存 GC error | `UPLOAD_FAILED` | 業務寫入失敗的機器碼；非維運 GC |
| `error_message` | text NULL | 否 | 使用者可見原因，不存 GC error | `Upload could not be completed.` | 使用者可見失敗理由；非維運 GC |
| `created_at` | timestamptz DEFAULT now() | 是 | 建立時間，UTC instant | `2026-12-28T00:00:00+00:00` | 建立時間；不與狀態變更時間混用 |
| `updated_at` | timestamptz DEFAULT now() | 是 | 應用業務或執行狀態最近更新；GC 純技術清理不刷新 | `2026-12-28T00:00:00+00:00` | 最後業務/執行轉移；刪除稽核及 GC 選取依據 |
| `updated_by` | text | 是 | 實際更新 NT 或 service actor | `user01` | 最後實際更新 actor；保留更新人稽核 |

### 3.9 robot_library_assets（18 欄） — Robot Library 資產

每列是一筆管理員維護的共用機器人或 Fab 靜態環境元件；廠商和分類分別引用通用字典。公開與邏輯刪除分開，保留已保存資產原檔。

| 欄位 | PostgreSQL 型別／約束 | 必填（DB） | 簡短說明 | 單欄示例 | 必要性／命名審查 |
|---|---|:---:|---|---|---|
| `id` | uuid PK | 是 | 共享模型 ID | `00000000-0000-4000-8000-000000000007` | 共享資產獨立 ID |
| `vendor_id` | uuid FK | 是 | common_configs 中 vendor ID | `00000000-0000-4000-8000-000000000005` | 廠商字典 FK、計數、遠端聯動 |
| `category_id` | uuid FK | 是 | common_configs 中 category ID | `00000000-0000-4000-8000-000000000006` | 分類字典 FK，與廠商獨立 |
| `vendor_group` | text GENERATED | 系統產生 | 常值 vendor；typed 複合 FK，非手動維護 | `vendor` | generated 常量：typed FK 防錯類引用，非人工重複 |
| `category_group` | text GENERATED | 系統產生 | 常值 category；typed 複合 FK，非手動維護 | `category` | generated 常量：typed FK 防錯類引用，非人工重複 |
| `name` | text | 是 | 共享模型名稱 | `Example Arm 01` | 查詢、顯示及資產識別 |
| `format` | text CHECK | 是 | glb / urdf / zip / 7z；不任意擴充現有 allowlist | `zip` | 解析器與現有格式限制，不能只靠文件名 |
| `reference_url` | text NULL | 否 | 原廠公開介紹 HTTP(S) link | `https://example.com/robot-arm` | 原廠選型外部連結業務需求 |
| `bucket` | text | 是 | 實際 bucket | `workbench-models` | 對象存儲定位，與 key 分存 |
| `file_manifest` | jsonb NULL | 否 | 驗證後模型＋真實視角及依賴 | @J7 | 完整模型、七圖、依賴，存儲權威 |
| `status` | text CHECK | 是 | staging / failed / unlisted / published | `published` | 上傳、失敗、未公開、公開；不混刪除 flag |
| `is_deleted` | boolean NOT NULL DEFAULT false | 是 | 庫資產邏輯刪除；保留 status、完整 manifest、關聯及檔案，暫無 purge | `false` | 保留原 status，全量 Admin 收集，禁止 purge |
| `revision` | bigint DEFAULT 0 | 是 | CAS token，非歷史 | `1` | Admin 編輯及發布競態 CAS |
| `created_by` | text | 是 | 上傳者 NT | `admin01` | 上傳原始身份，不等同發布/更新人 |
| `created_at` | timestamptz DEFAULT now() | 是 | 建立時間，UTC instant | `2026-12-28T00:00:00+00:00` | 建立時間；不與狀態變更時間混用 |
| `updated_at` | timestamptz DEFAULT now() | 是 | 應用業務或執行狀態最近更新；GC 純技術清理不刷新 | `2026-12-28T00:00:00+00:00` | 最後業務/執行轉移；刪除稽核及 GC 選取依據 |
| `updated_by` | text | 是 | 實際更新 NT 或 service actor | `user01` | 最後實際更新 actor；保留更新人稽核 |
| `asset_type` | text NOT NULL DEFAULT robot CHECK | 是 | robot：標準模型尺寸鎖定；fab_static：僅 GLB，僅組裝實例可縮放 | `fab_static` | 分組與伺服端派生實例尺寸能力，不等同廠商、分類或模型編輯權限 |

### 3.10 common_configs（10 欄） — 通用配置

每列一個 typed config 項；支援廠商／分類 CRUD、排序及可調整的 maintenance/workbench 政策。正式 Job 參數在 job_runtime_config；舊 job_policy 分組已移除。不存 secret。

| 欄位 | PostgreSQL 型別／約束 | 必填（DB） | 簡短說明 | 單欄示例 | 必要性／命名審查 |
|---|---|:---:|---|---|---|
| `id` | uuid PK | 是 | 配置項識別 | `00000000-0000-4000-8000-000000000005` | 穩定 FK 字典身份，key 不用重複到引用表 |
| `config_group` | text | 是 | vendor / category / workbench_policy / maintenance / robot_library_link | `vendor` | 區分廠商、分類及業務政策 |
| `config_key` | text | 是 | 組內唯一穩定 key/slug；不因顯示名稱變更而改 | `example-vendor` | 組內唯一 key，可新增配置列而非欄 |
| `config_value` | jsonb | 是 | 按 group/key 嚴格型別驗證；字典名稱、數值、廠商連結有序陣列 [{key,label,url,is_active,id?}]、媒體上限整數等，不存 secrets | `Example Vendor` | 依 key 的型別化值，如字串/數值/布林 |
| `sort_order` | integer DEFAULT 0 | 是 | 字典/UI 顯示排序 | `10` | UI 有序呈現（非名稱字母排序） |
| `is_active` | boolean DEFAULT true | 是 | 停用後不能新引用，既有引用有效 | `true` | 停用不再新引用，原 FK 仍有效 |
| `created_at` | timestamptz DEFAULT now() | 是 | 建立時間，UTC instant | `2026-12-28T00:00:00+00:00` | 建立時間；不與狀態變更時間混用 |
| `updated_at` | timestamptz DEFAULT now() | 是 | 應用業務或執行狀態最近更新；GC 純技術清理不刷新 | `2026-12-28T00:00:00+00:00` | 最後業務/執行轉移；刪除稽核及 GC 選取依據 |
| `updated_by` | text | 是 | 實際更新 NT 或 service actor | `user01` | 最後實際更新 actor；保留更新人稽核 |
| `remark` | text NULL | 否 | 參數用途、單位與真實取值邊界 | `Text 未取得 claim 的自動重派次數；0–10，不含首次派送` | 唯一實際值仍是 config_value；備註不參與執行判斷 |

### 3.11 結構化 JSON 示例

以下為新版資料字典的完整示意形狀；其中 V2.4 外部 payload 的結構維持既定協議，內部 manifest / model_properties 的 schema 仍須在實作與現行相容測試中驗證。樣例值非真實上傳或有效校驗摘要。

**J1 · Image/Video input_payload**

```json
{
  "bucket": "workbench-models",
  "mediaKey": "robotic_workshop/T001/jobs/00000000-0000-4000-8000-000000000001/input/source.png",
  "selectionKey": "robotic_workshop/T001/jobs/00000000-0000-4000-8000-000000000001/input/selection.json",
  "mediaSha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "selectionSha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
}
```

**J2 · Text input_payload（最終 prompt）**

```json
{
  "prompt": "設計具有一個固定底座與一個旋轉關節的治具。",
  "options": {}
}
```

**J3 · callback_receipt**

```json
{
  "claim": {
    "digest": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "ack": {
      "requestId": "00000000-0000-4000-8000-000000000003",
      "dispatchId": "00000000-0000-4000-8000-000000000011",
      "executionId": "00000000-0000-4000-8000-000000000012",
      "granted": true,
      "state": "accepted"
    }
  },
  "delivering": {
    "digest": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    "ack": {
      "requestId": "00000000-0000-4000-8000-000000000003",
      "dispatchId": "00000000-0000-4000-8000-000000000011",
      "executionId": "00000000-0000-4000-8000-000000000012",
      "event": "delivering",
      "applied": true,
      "state": "delivering"
    }
  }
}
```

**J4 · reserved_output_keys**

```json
{
  "bucket": "workbench-models",
  "modelKey": "robotic_workshop/T001/assets/00000000-0000-4000-8000-000000000004/model.glb",
  "views": {
    "front": "robotic_workshop/T001/assets/00000000-0000-4000-8000-000000000004/previews/front.png",
    "back": "robotic_workshop/T001/assets/00000000-0000-4000-8000-000000000004/previews/back.png",
    "left": "robotic_workshop/T001/assets/00000000-0000-4000-8000-000000000004/previews/left.png",
    "right": "robotic_workshop/T001/assets/00000000-0000-4000-8000-000000000004/previews/right.png",
    "top": "robotic_workshop/T001/assets/00000000-0000-4000-8000-000000000004/previews/top.png",
    "bottom": "robotic_workshop/T001/assets/00000000-0000-4000-8000-000000000004/previews/bottom.png",
    "iso": "robotic_workshop/T001/assets/00000000-0000-4000-8000-000000000004/previews/iso.png"
  },
  "receiptKey": "robotic_workshop/T001/assets/00000000-0000-4000-8000-000000000004/receipt.json"
}
```

**J5 · assets.file_manifest**

```json
{
  "model": {
    "key": "robotic_workshop/T001/assets/00000000-0000-4000-8000-000000000004/model.glb",
    "bytes": 1048576,
    "contentType": "model/gltf-binary"
  },
  "views": {
    "front": {
      "key": "robotic_workshop/T001/assets/00000000-0000-4000-8000-000000000004/previews/front.png",
      "bytes": 24576,
      "contentType": "image/png"
    },
    "back": {
      "key": "robotic_workshop/T001/assets/00000000-0000-4000-8000-000000000004/previews/back.png",
      "bytes": 24576,
      "contentType": "image/png"
    },
    "left": {
      "key": "robotic_workshop/T001/assets/00000000-0000-4000-8000-000000000004/previews/left.png",
      "bytes": 24576,
      "contentType": "image/png"
    },
    "right": {
      "key": "robotic_workshop/T001/assets/00000000-0000-4000-8000-000000000004/previews/right.png",
      "bytes": 24576,
      "contentType": "image/png"
    },
    "top": {
      "key": "robotic_workshop/T001/assets/00000000-0000-4000-8000-000000000004/previews/top.png",
      "bytes": 24576,
      "contentType": "image/png"
    },
    "bottom": {
      "key": "robotic_workshop/T001/assets/00000000-0000-4000-8000-000000000004/previews/bottom.png",
      "bytes": 24576,
      "contentType": "image/png"
    },
    "iso": {
      "key": "robotic_workshop/T001/assets/00000000-0000-4000-8000-000000000004/previews/iso.png",
      "bytes": 24576,
      "contentType": "image/png"
    }
  },
  "extras": [],
  "dependencies": []
}
```

**J5A · assets.source_material（兩種互斥結構）**

```json
{"type":"text","prompt":"Create a 6-axis robot arm with a parallel gripper."}
```

```json
{"type":"image","files":[{"key":"robotic_workshop/T001/assets/00000000-0000-4000-8000-000000000004/candidate/00000000-0000-4000-8000-000000000008/source/000.png","bytes":24576,"sha256":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef","contentType":"image/png","etag":"example-etag","mask":{"key":"robotic_workshop/T001/assets/00000000-0000-4000-8000-000000000004/candidate/00000000-0000-4000-8000-000000000008/source/000.mask.png","bytes":124,"sha256":"abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789","contentType":"image/png","etag":"mask-example-etag"}}]}
```

來源限 AI，text 精確鍵 `type,prompt`，保留正式生成的最終 prompt；image 精確鍵 `type,files`，依實際送出次序對應 1..16 張 JPEG/PNG。Image 單張／多張保留原始輸入，Video 保留16張實際來源影格（不保留 MP4）。每筆圖 descriptor 鍵 `key,bytes,sha256,contentType,etag,mask`；mask 為同資產 bucket 的巢狀 descriptor `key,bytes,sha256,contentType,etag`，固定相同序號 `source/000.mask.png`，MIME=image/png，原尺寸8-bit灰度二值非空。圖與 mask 均屬同一候選 source/ 前綴、非外部 URL、非原始上傳檔名；SHA256 小寫64hex。圖各 1..20,000,000 bytes、總量≤100MiB（Video 各≤2MiB，總量≤32MiB，由服務層判定），mask 各≤2MiB、總量≤32MiB，MIME 及 hash 依實際原件。既有 0017 歷史 descriptor 若全部缺 mask 仍可讀；不允許部分圖缺 mask 的混合資料；新成功資料必有完整配對，不能偽造舊資料。舊 MP4 模式 Video、匯入和組裝、已清理歷史圖像可 NULL。

**J6 · assets.model_properties**

```json
{
  "dimensionsMm": [
    1000,
    500,
    800
  ],
  "baseDimensionsMm": [
    1000,
    500,
    800
  ],
  "scaleXYZ": [
    1,
    1,
    1
  ],
  "jointPreset": {}
}
```

**J7 · robot_library_assets.file_manifest**

```json
{
  "model": {
    "key": "robotic_workshop/robot_library/example-vendor/robot-arm/00000000-0000-4000-8000-000000000007/robot.zip",
    "bytes": 524288,
    "contentType": "application/zip"
  },
  "views": {
    "front": {
      "key": "robotic_workshop/robot_library/example-vendor/robot-arm/00000000-0000-4000-8000-000000000007/previews/front.png",
      "bytes": 24576,
      "contentType": "image/png"
    },
    "back": {
      "key": "robotic_workshop/robot_library/example-vendor/robot-arm/00000000-0000-4000-8000-000000000007/previews/back.png",
      "bytes": 24576,
      "contentType": "image/png"
    },
    "left": {
      "key": "robotic_workshop/robot_library/example-vendor/robot-arm/00000000-0000-4000-8000-000000000007/previews/left.png",
      "bytes": 24576,
      "contentType": "image/png"
    },
    "right": {
      "key": "robotic_workshop/robot_library/example-vendor/robot-arm/00000000-0000-4000-8000-000000000007/previews/right.png",
      "bytes": 24576,
      "contentType": "image/png"
    },
    "top": {
      "key": "robotic_workshop/robot_library/example-vendor/robot-arm/00000000-0000-4000-8000-000000000007/previews/top.png",
      "bytes": 24576,
      "contentType": "image/png"
    },
    "bottom": {
      "key": "robotic_workshop/robot_library/example-vendor/robot-arm/00000000-0000-4000-8000-000000000007/previews/bottom.png",
      "bytes": 24576,
      "contentType": "image/png"
    },
    "iso": {
      "key": "robotic_workshop/robot_library/example-vendor/robot-arm/00000000-0000-4000-8000-000000000007/previews/iso.png",
      "bytes": 24576,
      "contentType": "image/png"
    }
  },
  "extras": [],
  "dependencies": []
}
```

### 3.12 逐欄審查結論

全部 123 個實體欄位已逐一核對資料粒度、業務用途、可推導性、命名及異常處理必要性，逐欄的最後一格即結論。維持必要的獨立事實，不為降低欄數犧牲 integrity。
- 本次改善：`admission_worker` → `admission_worker_id`，由 text 調整為 uuid，符合目前 Worker 程序 uuid4() 事實，避免任意文字 ID。舊欄需 migration 驗證可轉 UUID，非字串不可強行轉換。其他欄位保持前次已核准名稱，包括 `reserved_output_keys`、`is_competition_registered`、`is_deleted`。不改上游 Wire API。
- 容易誤判為重複但不可刪：admission 與 lease 識別、dispatch 與 execution ID、admitted/claimed/released 時點、busy 起始與最近、前端與 provider fingerprint、計畫 keys 與已驗證 manifest、source/kind/format、state/soft-delete/參賽 flag、created_by/updated_by、audit 三欄。各欄的相異語義見資料字典。
- 唯二可推導的 generated 常量 vendor_group/category_group 保留以讓 PG 本身強制 typed FK，不需人工維護；不是為了查詢而新增冗餘資料。
- 額外安全判斷：`lease_token` 與 `lease_until` 同時為空或非空；已授權的 `execution_id` 應對應 `claimed_at`；終態 `due_at=NULL`；成功已保存資產 manifest 非空；source_material 若有值須符合 J5A 且為 AI 資產；`is_competition_registered=true` 僅 saved assembly 且 is_deleted=false；`file_ops` asset/library write command 的 request_id 與 request_fingerprint 在合適類型時同時存在。目標 DB 以 CHECK 或交易層落實跨表規則。生成／輸入／檔案狀態的可空不是 UI 選填。
- 不新增 GC 日誌、版本或全量事件歷史。已保存邏輯刪除資產無 purge。維持 10 表 135 欄；角色名稱與優先權為獨立概念。

## 4. 身分、唯讀、模型與元資料

- 直接用官網 team_id，前端／自家 API 的 active team DTO／header 與授權查詢一致；不保留 workspace_id+team_id 雙重身份，不新增比賽 namespace。成員 JSONB 是明確的小型 aggregate 例外，並非宣稱符合教科書嚴格 1NF；目前整體匯入，不逐成員做高頻更新。GIN membership index；NT canonical。同一 NT 多隊預設第一隊、可切換；無資格獨立頁面。Admin 角色查詢依 NT，不要求隊伍成員身份。普通管理員不可管理管理員；超級管理員不可刪除最後一名超級管理員。隊伍管理目前只查詢/readonly。
- team_assets 將 team_id、asset_id 關係獨立，現在 UNIQUE(asset_id)；不在 assets 重複 owner ID。對 AI 資產，Job 的 team_id 與 owner 必須同交易核對；禁止跨隊引用，owner 設定後不可任意轉移。未來若確定分享需求才調整 unique 和權限，不預建共享角色。名稱查重跨 job/asset 時一致加鎖：先以 team+canonical name transaction advisory lock，查有效 pending job 與資產（索引 join），並所有 rename/create/decision 一致使用，不僅靠 UI。
- Admin 不受隊伍/全站 readonly 阻擋，除正式已報名作品。報名 flag 只有權威官網成功後才 true；僅 saved assembly，需 expected revision CAS，與保存互斥。若官網先確認再回調，需正式協議處理競態／補償，未有正式接口不可假造成功。未報名的已保存資產可正式覆蓋。同一 asset concurrent save A/B：同讀 rev=3，A 成功 → rev4，B 失敗提醒最新 modified by/time、重新載入；沒有編輯中的 DB draft、版本表、永久 edit lock。預覽不改原模型，URDF 尺寸/關節/所有相關檔案在一個保存操作內一致更新。
- 既有 dimensions / scale_xyz / joint_preset 合併成同一 typed model_properties（不是任意 key/value 垃圾桶）。實際 URDF 關節限位從 URDF 解析；jointPreset 是保存的角度/位移，尺寸 mm。dense mesh 可能維持 geometry 並以 logical scale 顯示，真正幾何 resize 則更新模型、dimensions 並重置 scale，需依原行為驗證。scene JSON 是組裝相對變換的唯一真相，不另存 assembly_items。
- 庫中 vendor_group/category_group 兩 generated 常值是唯一保留的可推導物理欄位：目的是以 (id,config_group) FK 強制類型，避免把分類 ID 塞成廠商。不人工保存/更新。兩字典獨立，停用不可新增引用；已引用不可硬刪。Library 編輯 metadata 可改 name/vendor/category/reference；不替換原檔。七視角自動 render，legacy 六視角不得偽造第七張。
- PromptCheck 只有 FE conversation/locale/stage/passed，使用既有 API；前端 passed 才可 submit，後端仍驗證業務身份與 schema，但不強制證明 passed，遵循明確信任前端的決議。最後提交 Job 才存完整版 prompt。直接呼叫者可能繞過產品引導，這不是安全授權功能。Image/Video segmentation 首先 FE 直打 Image2CAD；不經 Workbench 暫存原始檔。按生成才上傳實際所需 source 與 selection 到本平台 MinIO；Worker 傳既有兩個 key 與相關校驗資料。不修改同事 API。

### 4.1 資產邏輯刪除與管理員收集

- 兩張資產表統一 `is_deleted BOOLEAN NOT NULL DEFAULT FALSE`，和原本業務狀態是正交概念；不加 deleted_at/deleted_by，刪除命令在同一交易更新 revision、updated_at、updated_by。軟刪後原 status/state 不變（例如 saved/published），完整 file_manifest、使用者資產的 immutable source_material（如有）、MinIO 模型與七視角、依賴與 team_assets 關聯均保留；絕不建立退休 cleanup_keys，也不排程 purge。重複刪除是冪等，不刷新刪除稽核。
- 一般使用者所有 list/detail/download/選擇器/搜尋/計數必須以 is_deleted=false 過濾；不能直接用 ID 繞過。已邏輯刪除的資產不允許新的編輯、保存、發布、組裝引用，既有組裝的獨立 pins 仍有效。已報名凍結資產保持不得刪除的既有規則。刪除與保存、報名同一 row lock/CAS，提交後的 stale writer 不得覆蓋。
- Admin 跨隊資產檢視可明確包括已刪除項，展示刪除標識，授權下瀏覽、下載、收集最新保留的檔案；不重新公開、不預建 restore 或 purge API，待後續需求。正常頁面預設不顯示已刪除。名稱查重、庫發布計數只統計未刪除資產；若歷史同名可由資產 ID、隊伍、時間分辨。不影響 Admin 查看全量。
- **覆寫 ≠ 頁面刪除**。已保存模型的正式覆寫仍以候選檔案 + CAS 直接替換目前指標，僅其真正淘汰且無參照的舊檔進 GC。不保留每個編輯版本，不為已邏輯刪除資產 purge；未曾保存的廢棄生成結果與失敗上傳中間產物才依既有保留期限清理。
- 現行 deleted state/legacy soft delete 遷移：先從權威歷史資料映射 is_deleted=true；原有 saved/published/unlisted 狀態需從有效證據還原，未知列隔離核對、不得假造。不嘗試重建已被舊版清掉的檔案；未清的完整資產和現有 pending cleanup_keys 逐項核查，撤銷所有可能清掉這些已保存資產的候選。新舊 GC writer 禁止混跑。

## 5. Job 執行及重送

### 5.1 ID 生成時機、生命週期及責任

| ID | 誰產生 | 重送／重試 |
|---|---|---|
| generation_jobs.id | Workbench | 整個任務 J，不變 |
| generation_jobs.request_id | FE 初次提交 UUID A | 網路超時的同一操作沿用 A；全新操作才換。儲存一份 fingerprint 檢查 A 是否被異內容使用 |
| job_execute_log.id | 首次 Workbench；人工重試用該次 FE UUID E2 | AI requestId 正是此 ID；同一 Job 第一次 E1；確認失敗後人工 retry 新 E2；同一 E2 網路重送回既有行。同一 Job 不同時執行兩筆 |
| dispatch_id | Worker 新派送 epoch | Busy 或證明未 claim 後重派更新，不新增執行行 |
| execution_id | AI | claim 確認實際執行身份；有權執行後不任意更換 |

後端同一 transaction 插入/查重，持久化 logical UUID 後再 I/O。人工 retry 只接受同一 Job 既有輸入，不改名稱／prompt／source；同一 retry UUID 指向其他 Job/actor 必須拒絕。使用者沒有按重試時，FE 不自動發新的 UUID 或盲目重送；禁用 pending 按鈕；若重新整理失去原命令，從任務列表查現有 Job，不直接生成同名重複工作。Job fingerprint 用於第一筆 request admission，而非每次下載計算 SHA256。execute_fingerprint 獨立對應 V2.4 claim requestSha256，保護既有契約；不重複存使用者 request_id/fingerprint。首次發送前在同一狀態鎖下持久化 digest；不可因 HTTP timeout 就刪掉 epoch。人工 retry 無固定業務次數上限，但並發和輸入保留政策仍適用。

#### 全 Schema 的 ID 發放與重用規則

| ID／Token | 生成者／生成時機 | 生命週期及意義 |
|---|---|---|
| team_workspaces.team_id | 官網，正式隊伍建立時 | 匯入原 ID，平台不得另生成 workspace UUID |
| user_roles.nt | SSO / 使用者身份 | canonical NT，非新 UUID，管理員 NT 查表授權 |
| generation_jobs.id | Workbench 接受首次建立時 | Job 業務主鍵；人工重試仍同 Job |
| generation_jobs.request_id | FE 第一次提交按鈕 | 網路回應遺失重送同一命令，沿用 UUID；新需求才換 |
| job_execute_log.id | 初次由 API；人工 retry 使用該次 FE command UUID | 一次正式 attempt；即 AI requestId；未授權 Busy 重派保持不變 |
| job_execute_log.admission_worker_id | Worker 程序啟動，uuid4() | 程序生命週期固定；重啟新 ID；記錄占用名額者，非 AI Pod ID |
| job_execute_log.dispatch_id | 取得新 AI 派送額度時，uuid4() | 每次真正新派送更新；已授權執行、結果驗證、receipt 核對沿用原 epoch |
| job_execute_log.execution_id | AI 本地實例準備 claim，uuid4() | 指定實際授權運行實例；同一 dispatch 若被兩個 AI 實例接收，僅一個合法 claim |
| job_execute_log.lease_token | Worker 每次本地工作認領或故障接管，uuid4() | 即使接管同一 dispatch / 同一 Worker，仍必須換；穩定 CAS，heartbeat 只更新 lease_until |
| assets.id | Workbench 建立資產 | 穩定資產 ID，覆寫、軟刪不換；attempt_id 為 FK 不另生成 |
| team_assets.team_id / asset_id | 來自已有隊伍和資產 | 複合 PK，不再建 surrogate id |
| file_ops.id | 收到已提交的檔案作業或衍生清理 | logical operation UUID；派生清理身份確定性去重 |
| file_ops.target_id | 既有 target | 按 target_type 指向 asset/library/job/attempt，非額外生成 |
| file_ops.request_id | FE 到資產上傳／保存首次操作 | 同一命令重送沿用；Job 衍生清理 NULL，不重複 Job request_id |
| file_ops.candidate_prefix | 每次實體寫入嘗試配置唯一候選位置 | logical op 可相同，physical candidate 不共用，防舊 writer |
| robot_library_assets.id | Admin 建立共用模型時，後端生成 | 庫資產穩定識別，vendor/category ID 為現有 common_configs FK |
| common_configs.id | 新增配置項時，後端生成 | 穩定配置／字典 PK；group+key 唯一，停用/改顯示名不換 ID |

針對 Job ID 與 FE request_id：技術上新系統可用 client UUID 當 Job PK，但會改既有業務 ID 與重送範圍、歷史映射；本次保留兩者，責任清楚，不為少一欄引入遷移風險。Attempt 不再重複存 FE request_id 或 team_id。原本 lease_owner + fence 改單一 lease_token；execution_id 不與 dispatch_id 合併，admission_worker_id 不與 lease_token 合併。

**具體故障時序**：Job J → attempt R → Worker A 占額派送 D1 → AI G1 通過 claim → AI 回調完成 → Worker A 領取結果驗證（token L1）→ A 崩潰 → Worker B 接管驗證（token L2）。D1/G1/R/J 全部不變，沒有再次呼叫 AI；L1 無法寫入 PG。只有 D1 尚未獲授權，經原子撤銷/證明未 claim 後重派，才發 D2。

```mermaid
sequenceDiagram
 participant FE as 使用者前端
 participant DB as Workbench / PG
 participant A as Worker A
 participant AI as AI Pod
 participant B as Worker B
 FE->>DB: 首次提交 UUID Q
 DB->>DB: 生成 Job J、Attempt R；後端計算 fingerprint
 A->>DB: 認領，Worker ID W1 / lease L1 / dispatch D1
 A->>AI: execute requestId=R / dispatchId=D1
 AI->>DB: claim(D1, executionId=G1, requestSha256)
 DB-->>AI: grant
 AI->>DB: success callback D1,G1
 A->>DB: 認領驗證，lease L2
 Note over A: 驗證途中程序崩潰
 B->>DB: 租約過期，重新認領驗證 lease L3
 Note over DB,B: R/D1/G1 不變；不再派送 AI
 B->>DB: 核驗成功，以 L3 CAS 完成
```

**Fingerprint 結論：** 前端僅產生 request_id，不需要實作 request_fingerprint；後端自行依 canonical 請求（名稱、最終 Prompt 或媒體／selection 的實際內容摘要等）計算，同 ID 異內容拒絕。上傳 pending 時不可依賴尚未持久化的完整 input_payload，所以保留一份指紋。file_ops 僅資產獨立寫入命令保存其 request_id/fingerprint；Job 衍生作業不複製。execute_fingerprint 是既定 AI claim 四欄內容摘要，callback_receipt 內每事件摘要是回調去重，三者不可互代。已確認保留這些欄位，不增加表與欄。

### 5.2 六狀態與外部協議映射

```mermaid
stateDiagram-v2
  [*] --> queued
  queued --> dispatching: 原子占用 permit + epoch
  dispatching --> queued: 明確 Busy／證明未 claim 並撤銷 epoch
  dispatching --> dispatching: 回應不明，保留 permit 等核對
  dispatching --> running: claim 成功
  running --> running: delivering，只釋放 AI 額度
  running --> verifying: 成功 callback，立即排驗證
  running --> failed: 上游權威失敗或平台固定最終截止
  verifying --> succeeded: 模型＋真實視角驗證 & PG 交易
  verifying --> failed: 交付確認無效或固定驗證期限
  dispatching --> failed: 已證明未啟動之不可重試失敗
  succeeded --> [*]
  failed --> [*]
```

- accepted/delivering 是外部事件，不必各建內部狀態；原上游協議照收照回，權威 provider event、digest、ack、terminal payload 用有界 callback_receipt ledger 表達（非任意狀態歷史）。running 的 optional progress 照接受驗證不保存、不依賴；UI 顯示真實六個業務階段、非假進度百分比。保留 late duplicate / invalid epoch 驗證；同 event/同 digest 回覆原 ack；相同 event 不同內容拒絕；running 不得覆蓋 delivering/終態；外部 success 在 verifying 後才成功。
- `due_at` 是單一下一次工作時點，首次 now；Busy 退避、receipt 核對時更新；終態 NULL。沒有「任務固定等待 60 秒」設計。Worker 有空名額優先領 due now、空時短輪詢/喚醒，退避時間取 common_configs 動態項。Worker crash/短 lease 過期只代表本平台工作可重領，不代表 AI 已停止。
- readonly：普通成員未派送 queued 保留，當前 readonly 使 admission 不符合、UI 顯示暫停（衍生）。不加額外 paused 旗標；解除後再排。已保留但未 claim 的 dispatch 且 role/team 變更，claim 時重驗，禁止新啟動並由安全撤銷流程釋放；已 claim 則正常完成和 callback，禁止提前 release。Admin 即時查目前角色，移除 readonly_bypass_role_create_time；管理員撤權後不得享有未開始任務的例外。
- global/source runtime 鎖固定順序，短交易核對角色、隊伍、Job、狀態與 quota；SKIP LOCKED 分派。有效生成數 = COUNT(admitted_at IS NOT NULL AND released_at IS NULL)，全局與 source 分別限流，Image 個別 worker（用實際實例 ID）的 quota；Text 僅 source/global 不需 per-Pod 上限。config 降低時不搶佔已運行；無新名額直至自然 release。釋放單次：權威 delivering（算力已真正完成）或權威失敗／成功；未知僅保留至固定 generation/delivery deadline＋60s grace，最終精確 receipt 無效或不存在時 PG 交易標失敗、撤銷授權並釋放平台邏輯額度；不代表 provider 實際算力停止。provider claim 應按原 API 拒絕 stale epoch，透過 lease_token CAS 阻擋舊 worker；busy/reconciliation 守住邊界。外部調用／MinIO／渲染期間不占 PG transaction/row lock。
- 既有 callback-only 兼容舊版移除之前，preflight 確認沒有 legacy 執行尚未處理；不得擅改 AI 的 claim、callback、receipt 格式。現行 provider_state 有事件順序語義，轉換至 callback_receipt 必須完整保留權威水位，而非憑內部 state 猜測。

### 5.3 Job 欄位時序、配置來源與 callback 去重

現行 V2.4 文件第 6 節與 receipt_worker.py、v24_generation_worker.py、v24_callback.py 核對結果：以下是現行規格預設，而非已查詢公司 DB 實際值。新版不新增重複配置來源。

| 設定 | 預設 | 新版維護位置 |
|---|---:|---|
| lease_seconds | 240 秒 | AP env JOB_WORKER_LEASE_SECONDS |
| heartbeat_seconds | 30 秒 | AP env JOB_WORKER_HEARTBEAT_SECONDS |
| dispatch_grant_window_seconds | 45 秒 | AP env JOB_DISPATCH_GRANT_WINDOW_SECONDS |
| execute_deadline_seconds | 40 秒 | Worker 現行固定值 |
| max_dispatch_retries（image_video / text scope） | 3 / 1 次（0–10） | job_runtime_config 各來源；不包含首次派送 |
| dispatch_retry_base_seconds / dispatch_retry_max_seconds（image_video / text scope） | 30/90；60/60 秒 | job_runtime_config 各來源，來源獨立 |
| busy_alert_seconds / busy_cooldown_seconds | 300 / 60 秒 | job_runtime_config global |
| 正式生成／交付／確認寬限 | Image 600s / Text 1800s / 交付120s / 寬限60s，claim 時快照 | job_runtime_config：來源 generation_timeout_seconds；global delivery_timeout_seconds / reconcile_grace_seconds |

目前 lease/heartbeat/grant/execute/poll 固定於 Worker；併發與 admissionOpen 由 job_runtime_config，退避與重試政策同由 job_runtime_config。startup 驗證 2*heartbeat < lease、execute deadline < grant window；用 PG clock 判斷 persisted deadline。一次 admission 的 Worker UUID 在程序啟動時生成，記錄並發額度歸屬；lease_token 每次取得／接管重新生成，即使同一 Worker 重領也有不同 token。AI claim 後可清除 Worker lease，而算力額度保留。HTTP 超時後未授權的 D1 必須到 grant window 後原子證明未 claim、撤銷才能換 D2；成功 claim 的 G1 不得因 deadline/lease 超時換 dispatch。已授權的同 executionId 同 claim 在未 release 時仍可重放 grant。Busy 兩時間欄分別表達持續區間、近期觀察；若兩次 Busy 超過觀察窗口，重置起始時間。只有至少 2 個近期 Busy Job、觀察期無成功 claim 且達門檻才 cooldown，非單 Job 異常導致全來源停派。

既有不可變 execute 摘要：僅 requestId/sourceType/input/output，排除 dispatchId；UTF-8 遞迴 key 排序、無多餘空白、ensure_ascii=false、禁止 NaN，SHA256 小寫 hex。後端發送前持久化；AI 收到同 body 自算 requestSha256 並於 claim 回傳。新派送 epoch 開始時清空 execute_fingerprint，再於發送前持久化；同一 attempt 不變輸入得到相同結果，但不能拿舊 epoch 非空摘要冒充已發送。既有 schema 不改。實施須驗證新 sent marker 等價於歷史 sent_at guard。

callback_receipt 為每個已接收規範事件的摘要、原始 ACK、終態 payload；不存無限歷史。下面省略完整 64 位 digest、三 ID，正式 ACK 保證原內容不變：
```json
{
  "claim":{"digest":"sha256...","ack":{"granted":true,"state":"accepted"}},
  "delivering":{"digest":"sha256...","ack":{"event":"delivering","applied":true,"state":"delivering"}}
}
```
同 event 同 digest 直接回原 ACK，避免二次 release；不同 digest 或舊 dispatch/execution 拒絕。succeeded/failed 加權威原始 payload，驗證完才更新資產。接收 AI callback receipt 與 MinIO receiptKey 不是同一事物。reserved_output_keys 是預分配 bucket/modelKey/seven views/receiptKey，file_manifest 是驗證成功的真實檔案；只更改 Workbench PG 欄名，不改 Image2CAD/Text2CAD output request。

## 6. MinIO 資料及原子保存

PG bucket、key 仍分開，不改既有 V2.4。每個指標包含最新完整 verified manifest；示意：
```json
{"model":{"key":".../model.glb","bytes":12345,"contentType":"model/gltf-binary"},"views":{"front":{"key":".../front.png","bytes":1234,"contentType":"image/png"}},"extras":[],"dependencies":[]}
```
示意只列一個視角；正式生成依既有 API 的完整七視角名與 model artifact 及驗證資料，legacy 真實六張原樣顯示。sha256/bytes/contentType 等依既定 provider contract，ETag 不冒充 SHA；下載依 DB bucket/key，無需每次下載重算。reserved_output_keys 是未完成但已允許的輸出 key，manifest 是已確認檔案；不是相同內容的重複權威。組裝 dependencies 使用獨立 immutable owned copies/pins，不指向會被原模型覆蓋的活動檔案。

### 6.1 保存（包括 URDF 多個相關檔）
1. 點保存／上傳才建作業。以目標+actor+request UUID 防重，先核對 scope/name/revision，建立寫入中作業及唯一 candidate_prefix。建立候選之前先登記將寫入的精確 object keys；後續發現的依賴亦先登記再上傳。每一實體寫入嘗試 prefix 不重用。
2. 將全部檔案寫入候選位置（不是覆蓋 live objects），驗證完整性。所有長 I/O 都在 PG transaction 之外。
3. 短交易鎖目標、重驗權限、readonly、報名、is_deleted=false、revision、同一寫入 op 及 candidate_prefix，CAS 改 live manifest、model_properties、revision、audit，並把舊退休 keys 轉成 cleanup_keys；先前失敗候選不得漏掉。file_ops committed 與資產 pointer 同交易，任何一方失敗一起 rollback。
4. HTTP 回應遺失，查唯一 request op：committed 回已保存身份及目前結果，不做第二次 overwrite；failed 顯示錯誤、使用者重新操作。若同 request 重試未完成且確定已失去舊 writer，撤銷舊 candidate fence，新的候選不能與舊路徑相同。依規格維持 first acceptance，而不是假裝當前資料就是歷史 response。正常業務失敗時不自動續傳；崩潰留下 writing。
5. 舊 writer 晚到無法 finalize，舊 live manifest 不受影響。對 file_ops 不增設 expires_at/gc_after/finished_at/lease 欄位；以交易鎖、candidate_prefix CAS、服務層有界 I/O timeout 與 stale 作業清理隔離。對慢／仍可能寫入的 writer，先停止或證明超過請求上限，原子改 failed 後另外等安全期，不刪正在寫的候選。不是 GC 代替重試。
6. 裁切：原模型仍有效，preview Render 即時計算不留 table；按正式保存重新計算並確認 revision/authorization，不信任前端候選 key。Render 即時 HTTP，不進 AI job queue。已保存的組裝是自己一份 immutable dependencies。

### 6.2 每日 GC（非全表／bucket scan）

共同配置值為建議初始值（可由授權管理 UI/DB 調整，生效後需驗證合法範圍）：
| group | key | 預設 / 用途 |
|---|---|---|
| maintenance | gc_run_time | 00:00，Asia/Taipei；一日一次 |
| maintenance | orphan_grace_hours | 24；terminal retired / 已隔離失敗候選安全期 |
| maintenance | receipt_retention_days | 30；已確認終態 receipt |
| maintenance | discarded_retention_days | 90；未曾保存且已廢棄的生成輸出保留；禁止作用於邏輯刪除的已保存資產 |
| maintenance | job_input_retry_hours | 24；失敗 Job 暫留輸入供使用者 retry；不是檔案寫入 expires_at |
| maintenance | gc_last_success_date | 系統寫入成功日期；不新增 scheduler table |
| job_runtime_config image_video / text | max_dispatch_retries | 3 / 1；0–10；只計未授權自動重派，不計正常排隊 |
| job_runtime_config image_video / text | dispatch_retry_base_seconds / dispatch_retry_max_seconds | 30 / 90；60 / 60 秒，來源獨立線性退避；較長 retryAfterSeconds 優先 |
| job_runtime_config | generation_timeout_seconds / delivery_timeout_seconds / reconcile_grace_seconds | 新固定兜底期限；舊對帳設定已移除 |
| job_runtime_config global | busy_alert_seconds / busy_cooldown_seconds | 300 / 60 秒，沿用現行 V2.4 規格預設；部署前依 AI capacity & 延遲測試調整 |
| workbench_policy | global_read_only | false；普通使用者是否允許寫入 |
| vendor / category | 實際 slug | config_value 字典資料；不加每個配置欄位 |

固定連線、HTTP、dispatch grant、lease/heartbeat 等技術 timeout 仍在 AP env，依已核准部署值驗證關係；不能與 job_business_retention 混淆。針對每日執行不需額外 AP/Pod/Queue。既有 Worker 維運 loop 用 PG session advisory lock（專用單連線、避免 transaction 長鎖，崩潰自動釋放）和 gc_last_success_date 做 cluster-wide daily claim；重啟可補今日漏跑。清理整個合格候選集，不配置每批上限；逐條/短交易提交，MinIO 刪除於 DB 鎖外。失敗次日重試，部分刪除成功只移除該 keys。stdout 結構化 log 包含執行時間、數量、耗時、錯誤；公司 PaaS 若已收集可以查，不新增 PG log/stats 表。

索引驅動步驟（示意 SQL）：
```sql
SELECT id,target_type,target_id,bucket,cleanup_keys
FROM workbench.file_ops
WHERE state IN ('committed','failed')
  AND cleanup_keys <> '[]'::jsonb
  AND updated_at <= now() - make_interval(hours => :grace_hours)
ORDER BY updated_at, id;
-- partial index (updated_at,id) WHERE state IN (...) AND cleanup_keys <> '[]'
```
stale writing 另用 partial (updated_at,id) where state='writing'；失敗時先終止作業、atomic failed/fence，待更新後安全期再清。已完成 Job：input_state ready 且末次執行 succeeded，或者 failed 且超過 retry retain 才進入 deleting；未派、running、未知、仍有待執行的重試不能刪除。先在一個 DB transaction 鎖 Job/attempt、檢查狀態、切 deleting 並登記 exact input keys 到 file_ops；成員此後 retry 拒絕並提示重新提交。Text 無 MinIO input 不建此 op。刪完 input_state deleted；保留 Job 最終 prompt 或 metadata/身份及終態。已確認終態 receipt/廢棄輸出的精確 key 由 reserved_output_keys 和已驗證資產的實際清理事件產生，去重的 file_ops job_output（target_id=attempt.id）記錄；receipt retention 和 discard cutoff 分開判斷，純清理 op 不再複製 request/fingerprint；以 target_type/target_id 與退休事件的穩定作業 UUID 防重，避免同一終態反覆建立清理工作。僅未曾保存且已廢棄的生成輸出可以撤銷未採納的指標、將 exact keys 轉給 file_ops；已保存資產及其邏輯刪除狀態完整保留 manifest，不能加入清理候選，不能因 is_deleted=true 移除任何現行引用。未確認終態、仍占 permit、仍可被使用的輸出不能清。callback_receipt 內有界 receipt 已清標記，不新增 GC 欄，保留 callback 去重與安全身份。

對候選按 target_type set-based JOIN 取當前資產/Job manifest 和 active op；不用逐檔下載/Hash、MinIO LIST 或全表逐列比對。比較精確 bucket + key，所有自有候選 path 永不重用；只刪已退休且沒有任何有效 manifest 引用（包括已邏輯刪除資產）或 active pin 的 key，對 legacy 跨資產共享 key 先遷移為獨立 owned pin 或隔離，不可用 prefix 猜。鎖下確定退休後禁止再引入已退休 key，這消除確認與 DELETE 間 TOCTOU。DeleteObjects 結果逐 key 處理；不存在可視作冪等成功（以實際 MinIO SDK 語義驗證）。清完 cleanup_keys 移除成功項，不刷新 op terminal updated_at、不刷新資產 last edit。GC Error 只 log。仍有錯誤的 key 留次日，保留 trace id，不另設 gc_after/expires_at/statistics。

歷史 Job/attempt/最小 idempotency identity 不任意硬刪，因 UUIDv4 無可信建立時刻且 assets FK；清除中間檔和重 payload（不刪 callback 驗證必要證據）。舊 client 長時間重送仍不得當新任務。日誌保留期限由 PaaS 管理，不增加 DB 欄位。已保存資產（含邏輯刪除）暫無 purge 或到期規則；未來若有另行核准的清理政策才實作。

## 7. 跨表一致性、索引與查詢規則

| 情境 | 約束與索引 |
|---|---|
| team isolation | generation_jobs.team_id FK + (team_id,created_at,id)；team_assets PK(team_id,asset_id)、UNIQUE(asset_id)；授權 join；資產生成 team 同交易核對 |
| 初次提交／正式重試 | UNIQUE(team_id,created_by,request_id)；UNIQUE(job_id,attempt_no)；partial unique(job_id) where state nonterminal；retry ID PK |
| 並發／回調 | partial index active permits by admission_worker_id/job_id，來源從 job join 取得；UNIQUE 非 NULL dispatch_id / execution_id；(state,due_at,id) partial nonterminal；lease expiry |
| 資產首頁 | team_assets(team_id,asset_id) join assets，state=saved AND is_deleted=false；Admin 明確查詢可不加 is_deleted 條件；asset attempt UNIQUE；查隊伍有效名稱加 advisory lock；EXPLAIN 後依實際量加索引 |
| library | common_configs UNIQUE(group,key)、UNIQUE(id,config_group) typed FK；status=published AND is_deleted=false vendor/category partial 索引，排序搜尋用適當 index；字典新增/停用交易保護 |
| 多檔保存 | partial unique(target_type,target_id) active writing；非 NULL request UUID 對 actor 的 partial unique；清理 & stale partial index，target lookup；polymorphic 對象存在/同 scope 必須 enforced service 交易與刪除前檢查 |
| Job／資產名／狀態 | 跨表限制不使用 CHECK 假裝 FK；寫入路徑一致加鎖，freeze/save/retry 競態 E2E |
| audit | 所有欄位真實 COMMENT；updated_at 不因 GC 或輪詢改模型；attempt 終態 updated_at 為終止時間，late duplicate callback 不變更；GC-only key 清理不改時間 |

不新增 Redis、MQ、分區、物化視圖、長期細粒度歷史或 worker 微服務。實際生產吞吐、索引選擇須用公司等量資料及 EXPLAIN ANALYZE、並發測試，非欄位數推論。

## 8. 最終六輪審查（設計審查，非執行測試）

| 輪次 | 專查的同類錯誤 | 查核與最終決策 |
|---|---|---|
| 1 資料模型與范式 | 雙 ID、重複外鍵、1:1 無意義拆表、欄位數 KPI | 同一 team ID 去除 workspace UUID；attempt 只存 job_id；team_asset 關聯留擴展性但用 UNIQUE 保持單 owner。成員、manifest、model_properties 是原子 aggregate，具體 schema 而非藏冗餘，FK typed generated 是有完整性價值的例外。 |
| 2 語義、欄位、狀態 | editable/is_active/visible、publish/update、finished/updated、deadline 重複及通用配置加欄 | single read_only、single is_competition_registered、資產 state/status 與 is_deleted 正交且無 deleted 枚舉、六 job state；統一三 audit 欄；取消 progress 持久化、prompt conversation、cut intent、role snapshot、GC 日期欄。common config key/value row；runtime hot quota 專表，admission_open 有保留上限停開的獨立用途。 |
| 3 重送、異步及並發 | 重複 request UUID/fingerprint、attempt 變更錯欄、timeout 盲重派、額度提前 release | 第一筆 Job fingerprint 一份；retry UUID = attempt ID；AI claim digest 是另一個既有協議義務。自動重派不新增 attempt，epoch/lease CAS，權威 callback ledger；permit 由權威終態／delivering 或平台固定兜底終止交易單次 release；source/global row locks。Readonly 及當前角色／成員於首次 claim 重驗；未知在固定最終截止前保留邏輯額度，不代表實際算力停止。 |
| 4 交易、MinIO 保存與清理 | 重複 bucket 語義、草稿、GC full scan、過期欄、人為清理後更新时间被污染 | bucket/key 不改外約；candidate+atomic pointer swap；cleanup_keys exact；無 expires_at/gc_after，daily once、orphan grace 共用；不刪 active 及任何邏輯刪除已保存資產、typed indexed owner join；partial delete retry，stdout log，不落 GC stats。 |
| 5 安全及業務相容 | admin 例外可能越權、跨隊 FK 消失、報名 freeze 假成功、PromptCheck 混安全功能 | Team_asset owner 唯一、同交易授權；管理員即時重驗，已報名不可改，官網正式結果需 CAS/補償；PromptCheck 不落 PG，明確產品前端 gate；provider API 及 format allowlist 不改，真實舊六視角保留。 |
| 6 反向核對、遷移與效能 | 遺失欄位後舊 code 仍引用、未終態、舊 shared keys、刪除身份導致重送復活 | 每個刪除欄都有替代或實際無用理由；10 表 135 欄總數核對。migration preflight/backfill/constraints/comment、舊 worker drain、真 PG/MinIO callback & UI E2E；保持三倉同 branch，不合 main 直到驗收。 |

**審查結論：可作為實施定稿。** 六輪是對最新設計、現有 source evidence 的桌面推演和修正，不等於六次已跑 migration 或實機壓測。重點不是欄位越少越好，而是**同一事實只有一個權威來源，任何欄位都能指向真實業務或故障處理機制**。仍需正式上線驗收。

## 9. 發版門檻

1. 實際 PG read-only preflight 舊 workspace → official_team_id 映射唯一；FK、role/readonly、official published_ref/舊 editable、job active permits、legacy provider、manifest/keys/pins、legacy soft-delete 狀態與待清理 key（保護已保存資產）、歷史 callback snapshots、業務 audit、common configs；不核對不改正式資料。失敗回滾與備份先演練。
2. 新 Alembic revision，歷史 0001–0013 不改。expand/backfill/validate constraints/COMMENT，避免混跑舊 writer；未結束 AI 等權威結果再切換。資料欄變更不修改 provider OpenAPI 檔，不執行 MinIO deletion migration。需要 retain semantic identity 的舊資料不可硬刪。
3. 查詢全 repo 替代 legacy columns/routes：API / workers / FE / Render；前端 team ID、readonly、phase、job list、seven previews、selected asset update NT/time；Render 保留 sync HTTP 及既有剪裁界線。就緒／存活探針、env、OAuth2 upstream 不回退。
4. 真 PG/MinIO + mock provider：2/4/8 pods、Busy、claim timeout、lost response、same UUID/不同 body、retry 同 ID、callback duplicate/out of order/old epoch、Pod restart、readonly/role revoke、quota 降低、兩人同時 edit、save vs registration、軟刪 vs save/registration、普通使用者直接 ID 無法取得邏輯刪除資產、Admin 全量檢視下載、邏輯刪除跨 GC 週期仍保留所有檔案、cross-team、typed dictionary、stale writer、半批刪除、GC 崩潰、receipt retry、old 6、新 7，實際 URDF 多檔替換，18 locales UI 及視覺/交互。不要用單測冒充 E2E；量測 RPS/PG CPU/memory/連線池與 query plan。
5. 三倉新契約文件／ERD／DDL 與實作一致；external API 的文件與 schema byte diff 驗證無協議變更。跑完整新 migration staging、測試及 CI；先 push 日期分支 `feat/workbench-20261227-ap-prefix-rbac`，按使用者最新明示再 merge main。未跑真實同事端與公司環境不宣稱 Production Ready。

## 10. 核對來源（現行 code，不代表新稿已實作）
- [現行架構與 PG](https://github.com/CurrentTi1024/secure-3d-render-api/blob/aa26f5f56ffc50f38a67a4a095d65e87556ba270/docs/v2.4/Workshop_V2.4_Architecture_and_PG.md)
- [generation_service.py](https://github.com/CurrentTi1024/secure-3d-render-api/blob/aa26f5f56ffc50f38a67a4a095d65e87556ba270/src/workshop_api/generation_service.py)：提交、輸入、retry、asset decision、receipt GC。
- [v24_generation_worker.py](https://github.com/CurrentTi1024/secure-3d-render-api/blob/aa26f5f56ffc50f38a67a4a095d65e87556ba270/src/workshop_api/v24_generation_worker.py)：fingerprint、busy timestamps、退避；[v24_callback.py](https://github.com/CurrentTi1024/secure-3d-render-api/blob/aa26f5f56ffc50f38a67a4a095d65e87556ba270/src/workshop_api/v24_callback.py)：claim、權威 event、optional progress、release；[receipt_worker.py](https://github.com/CurrentTi1024/secure-3d-render-api/blob/aa26f5f56ffc50f38a67a4a095d65e87556ba270/src/workshop_api/receipt_worker.py)：admission、due、lease、舊 role snapshot、維運。
- [editor.py](https://github.com/CurrentTi1024/secure-3d-render-api/blob/aa26f5f56ffc50f38a67a4a095d65e87556ba270/src/workshop_api/platform/editor.py)、[metadata.py](https://github.com/CurrentTi1024/secure-3d-render-api/blob/aa26f5f56ffc50f38a67a4a095d65e87556ba270/src/workshop_api/platform/metadata.py)：模型 metadata、保存及 audit。
- [PostgreSQL constraints](https://www.postgresql.org/docs/current/ddl-constraints.html)、[SELECT locking](https://www.postgresql.org/docs/current/sql-select.html)。實作依已部署 PG 版本驗證。

### 0015 增量：Robot Library 廠商連結及 NT 查詢

0015 seed 的 15 筆外部連結，於 0022 合併成一列 `robot_library_link/links`；保留 DBA 已調整的名稱、URL、排序、停用狀態及既有 ID。每個項目含 `key,label,url,is_active`，選填 `id`（新項可省略，由 API 依 key 推導），以陣列順序呈現。整列 `is_active=false` 隱藏全部，單項 `is_active=false` 隱藏該項。API 不提供寫入。範例（替換整組前先讀取現值）：

```sql
UPDATE workbench.common_configs
SET config_value = '[{"key":"fanuc","label":"FANUC","url":"https://www.fanuc.eu/eu-en/robot-finder","is_active":true}]'::jsonb,
    updated_at = clock_timestamp(), updated_by = 'admin_nt'
WHERE config_group = 'robot_library_link' AND config_key = 'links';
```

0014 已有 `user_roles.nt` 小寫 CHECK 與唯一 PK、team_workspaces.members 小寫正規化 CHECK，因此不新增冗餘 index；SQL 對查詢 NT 參數執行 lower()，角色 PK 及 roster GIN 仍可使用。既有欄位與關聯維持不變。身份／隊伍授權用 SQL lower() 查詢並於後續交易重檢；個人帳號仍在服務端正規化。

### 0016／0018／0021 — 媒體業務政策（無新增欄位）

`workbench.common_configs` / `workbench_policy`：

| config_key | 預設 | 範圍 | 說明 |
|---|---:|---:|---|
| image_max_mb | 10 | 1..20 | 單照與多照每張原件，十進 MB ×1,000,000 bytes |
| video_max_mb | 200 | 1..200 | 前置影片原件大小（瀏覽器預檢及 Provider 真實解碼），同上 |
| video_max_seconds | 180 | 1..180 | 前置影片真實解碼長度；正式生成核對最後選定 PTS，秒 |
| multi_image_max_count | 16 | 2..16 | 多角度照片數量 |
| image_file_types | `["image/jpeg","image/png"]` | 已部署圖像解碼能力內非空唯一 MIME 清單 | 原件圖像格式；API 提供 JPG/JPEG/PNG 副檔名別名 |
| video_file_types | `["video/mp4","video/webm"]` | 已部署影片解碼能力內非空唯一 MIME 清單 | 原始影片格式；API 提供 MP4/WebM 副檔名別名 |

有效多圖總量 = min(image_max_mb×1,000,000×multi_image_max_count,104857600)。業務配置與 Provider 獨立安全硬限制分離。DBA 直接更新 JSONB 整數或 MIME array，無 CRUD UI、無重啟；例如 `UPDATE workbench.common_configs SET config_value='12'::jsonb, updated_at=clock_timestamp(), updated_by='approved_operator' WHERE config_group='workbench_policy' AND config_key='image_max_mb';`。每次進入生成頁先取得 context，前端依返回值渲染及檢查，不另設政策範圍；提交時 Workbench 重新讀取配置、驗證真實圖像檔與影片影格配對及最後選定 PTS（不重解碼原影片），最終提交交易鎖定配置列；未找到/錯誤配置則拒絕提交。


### 0017 — 資產來源保存：assets.source_material（新增一個 nullable JSONB 欄位）

- 生成成功回調：確認 job source type，text 取正式 job 最終 prompt；image／video 從已驗證原件（單圖、內部多圖 ZIP 或16張影片影格 ZIP）及 selection 複製各圖片與其正式配對 mask 至資產專屬候選 `source/` 路徑，按原始順序記錄 descriptor（0018 的配對保存）。驗證完整性後，以既有 file_ops／交易 fence 同步提交資產指標與 pending_review、attempt succeeded；任何複製/驗證失敗不得先宣告成功，舊回調不得覆寫已提交來源，重送冪等。新增驗證與資料庫約束，不改 claim/callback 外層 wire；影片正式輸入改為 16 組影格／mask。
- 正式保存、改名、裁切、模型覆蓋、邏輯刪除維持同一 source_material（歷史原始輸入不隨模型工作內容更動）。來源不混入 file_manifest，不進一般退休模型檔清單；GC 必須保護仍被 asset source_material 引用的精確 keys，包括邏輯刪除資產，不掃 MinIO 全桶。一般瀏覽器 API 不回傳原始儲存 keys。
- 成功但未決定的 pending_review 候選保留模型、預覽與來源，可回工作台續用；正式輸入 ZIP／selection 在來源原子保存後按每日 GC 安全期清理。關頁不取消正式 Job，失敗仍可重試期間保護必要輸入。明確廢棄的 discarded 資產依既有 90 日留存及安全期清除 source_material、登記精確 keys 同筆交易處理；中間 Job 上傳 ZIP、selection／mask、失敗候選依原政策清理；保留的最終 source 圖及 mask 不列為 retired keys。舊 text 可用有效的正式 prompt 回填；已清除的歷史圖像留 NULL，無法復原。無新表／欄位分拆／長期對話紀錄，僅 10 表 135 欄。

三輪設計核對：① 最小資料粒度與欄位互斥，僅一個 tagged JSONB；② 儲存失敗、回調重送及 GC 的原子性/精確 key 保護；③ 向前相容、隊伍權限與隱私，外部影片輸入明確同版切換、不曝光 object key，舊圖像缺失明確記錄。以上為設計核對，實際 migration、真 PG/MinIO 與回調壓測以測試報告為準。

### 0018 — 多視角照片 16 張與生成來源配對

Migration `0018_multi_image_count`：不增加欄位或資料表；擴大 common_configs 數量與 assets.source_material 的原始圖 descriptor 上限，將舊值8升至16（無法辨識曾手動設定的8與舊預設，依本次要求同步提升），保留 DBA 更低的設定。單圖原件與總量安全上限、總解碼像素預算不變，避免將 16 張上限誤解為可上傳 160 MB。正式資產保存最終使用的圖片／mask（含影片16幀）與最終 prompt，既有 source_material JSONB 支援巢狀 mask descriptor。歷史缺 mask 僅保留現有資料，無回填臆造。


### 12/30 平台期限快照

12/30 現行 Workbench 自身終止契約（Image/Video 與 Text 共用）：正式 claim 時以 PG 時鐘固定 generationDeadlineAt，Image/Video 預設 600 秒、Text 1800 秒（job_runtime_config 各來源列的 generation_timeout_seconds）；排隊、BUSY、execute HTTP 不計。delivering 不延長期限，最多為 min(原期限, delivering 時間+delivery_timeout_seconds（預設120）)。首次到 deadline 查精確 receipt，缺失／不合法到固定 deadline+reconcile_grace_seconds（預設60） 再查一次（單次讀取整體10秒；Worker 掃描、PG/儲存中斷或重啟可能造成延後）。有效終態依原流程；最終仍無有效 receipt，PG 鎖下原子 failed、釋放 Workbench 邏輯名額、清 lease/due_at、discard staging 資產、記錄 callback_receipt.platformTimeout；GENERATION_TIMEOUT（未 release）或 DELIVERY_TIMEOUT（已 release）。成功回呼後交付驗證沿用 claim 快照中的 delivery_timeout_seconds（預設120秒）。禁止逾時終態後任何 stale callback/claim 更改結果；手動 retry 建立新 attempt 和獨立資產路徑。服務仍應在自己的硬截止停止推理及寫檔，Workbench 兜底僅撤銷平台授權，不能證明遠端物理 GPU/API call 已停止；Image 本地每 Pod 原子鎖，Text 實際 API key 容量節制依 provider。晚到匹配的終態 callback 對舊模型及七視角嘗試即時精確刪除（5 秒預算，失敗以原 file_ops 兜底），無 callback 則每日 GC 依 existing orphan grace 清理並於 receipt retention 窗口重新檢查同一組 keys；逾窗口若晚到 callback 仍可重登。receipt 依既有 retention 保存。無新增表欄位、無外部 wire 變更。

### 0019 — 正式生成派送線性退避

0019 遷移 `0019_dispatch_backoff` 不增加表或欄位。將有效舊預設組合 5/60 更新為 30/90；非舊預設組合維持原值。正式任務首次後三次重派，退避 `max(retryAfterSeconds, min(base × dispatch_retry_count, max))`，無 jitter。若 base 缺少或停用且 DBA 自訂 max 小於預設 base，僅調低預設 base，不改明確配置。前置互動 API 與 callback 重送策略不受影響。無效 job_policy 暫停新派送；未送出或授權窗已到期證明未 claim 可安全以 DISPATCH_POLICY_INVALID 終止；既有已授權的終態 callback 與超時回復不依賴此配置。


### 0020 — 營運策略動態化（無新增表／欄位）

使用現有 `workbench.common_configs` 和 `workbench.job_runtime_config`，維持十張表；0023 後 133 欄、0025 後 134 欄、0026 後 135 欄。前台值是 JSONB typed value（整數、布爾、MIME array 等）；正式 Job 政策使用 scope 列的 integer 欄位；DBA 修改後新操作生效，不需重啟。既有有效配置不覆寫。部署遷移 Job 須提供現有自訂 timeout env 供一次性搬移，並於上線前比對；舊 claim 使用既有 callback_receipt.timing，不隨配置更改重新計算。Provider 仍有獨立硬截止，需共同調整。

| group | key | 預設 | 單位／生效 |
|---|---|---:|---|
| job_runtime_config / image_video | generation_timeout_seconds | 600 | 秒；新 claim |
| job_runtime_config / text | generation_timeout_seconds | 1800 | 秒；新 claim |
| job_runtime_config / global | delivery_timeout_seconds | 120 | 秒；新 claim；不延長原生成截止 |
| job_runtime_config / global | reconcile_grace_seconds | 60 | 秒；新 claim；有限次對帳 |
| workbench_policy | prompt_check_timeout_seconds | 300 | 秒；新 promptCheck 請求；transport ceiling 另配置 |
| workbench_policy | interactive_retry_base_seconds | 10 | 秒；前台精確 BUSY 的線性退避，與正式 Job 派發分離 |
| workbench_policy | editor_frame_timeout_seconds | 60 | 秒；新編輯 frame 請求 |
| workbench_policy | editor_save_timeout_seconds | 90 | 秒；新 foreground/save 請求 |
| workbench_policy | surface_edit_enabled | true | boolean；DB 啟用且部署 Render 具真實能力才可執行 |

硬安全预算、gateway 和 native capacity、API keys / URL / CA、SSO 均非 DB 頻繁業務配置。不新增維護 API；以既有 config 寫入或 DBA 更新行，維持 updated_at/updated_by。已授權任務之終態與逾時回復不依新配置。

### 0021 — 支援檔案類型及有效瀏覽器策略

新增 common_configs.remark 一欄及完整基礎資料列，無新表；預設不縮減既有格式。舊的 20 MB、200 MB、180 秒、16 張為 Provider／解析器硬能力；與 DBA 業務值分開，前端不再複算上限。PromptCheck、editor frame/open、save/import/library upload 的有效 HTTP 等待由 access/context 回傳，避免固定前端 timeout 提早終止。

### 0025 — 任務邏輯刪除

`generation_jobs.is_deleted boolean NOT NULL DEFAULT false`；顯式刪除終態任務後隱藏清單、禁止重試及復活，保留原 request ID、attempt 關聯及 callback fences 供精確 GC。正式已保存資產只作邏輯刪除。0025 遷移後十張表、134 欄。

### 0026 — 共用 Fab 環境元件

只新增 `robot_library_assets.asset_type` 一欄，既有機器人自動填入 `robot`，Fab 環境元件為 `fab_static` 且格式必須 GLB。管理員以現行上傳及發布流程維護，不新增表或資產檔案種類。使用者組裝僅改 scene instance 的 dimensionsMm，原庫模型及 manifest 不變；組裝依賴快照存可信 assetType，舊 pin 缺型別仍鎖定。現行 schema 十表 135 欄。
