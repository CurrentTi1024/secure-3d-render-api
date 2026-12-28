"""Consolidate Workbench database to 10 tables / 123 fields.

The prior tables move to a restricted transaction-local staging namespace for verified backfill;
it is dropped before the migration commits.
No MinIO objects or public legacy tables are deleted.
"""
import os

from alembic import op

revision = "0014_workbench_schema_v24"
down_revision = "0013_workbench_team_members"
branch_labels = None
depends_on = None

OLD_TABLES = (
    "team_workspaces", "user_roles", "generation_jobs", "job_execute_log",
    "job_runtime_config", "assets", "asset_write_ops", "robot_library_assets",
    "common_configs", "prompt_check_conversations", "surface_cut_intents",
)
ARCHIVE = "workbench_archive_0013"

HELPERS = (
    """CREATE FUNCTION workbench.valid_v24_manifest(v jsonb, fmt text)
    RETURNS boolean LANGUAGE plpgsql IMMUTABLE STRICT SET search_path=pg_catalog AS $$
    DECLARE view_keys jsonb; flat jsonb; m text;
    BEGIN
      IF jsonb_typeof(v) IS DISTINCT FROM 'object' OR
        jsonb_typeof(v->'views') IS DISTINCT FROM 'object' OR
        jsonb_typeof(v->'model') IS DISTINCT FROM 'object' OR
        jsonb_typeof(v->'extras') IS DISTINCT FROM 'array' OR
        jsonb_typeof(v->'dependencies') IS DISTINCT FROM 'array'
        OR (SELECT count(*) FROM jsonb_object_keys(v))<>4 THEN RETURN false; END IF;
      m:=v->'model'->>'key';
      SELECT jsonb_object_agg(key,value->>'key') INTO view_keys FROM jsonb_each(v->'views');
      flat:=jsonb_build_object('model',v->'model')||(v->'views');
      RETURN coalesce(workbench.valid_manifest(flat,m,view_keys,fmt)
        AND workbench.valid_extra_files(v->'extras',v->'dependencies',m,view_keys),false);
    END $$""",
    """CREATE FUNCTION workbench.valid_cleanup_keys(v jsonb)
    RETURNS boolean LANGUAGE plpgsql IMMUTABLE STRICT SET search_path=pg_catalog AS $$
    BEGIN
      IF jsonb_typeof(v)<>'array' OR jsonb_array_length(v)>4096 THEN RETURN false; END IF;
      RETURN NOT EXISTS(SELECT 1 FROM jsonb_array_elements(v) x
        WHERE jsonb_typeof(x)<>'string' OR NOT workbench.safe_key(x#>>'{}'))
        AND (SELECT count(DISTINCT x) FROM jsonb_array_elements(v) x)=jsonb_array_length(v);
    END $$""",
)

STATEMENTS = (
    "CREATE TABLE workbench.team_workspaces (\n team_id text NOT NULL,\n team_name text NOT NULL,\n members jsonb NOT NULL,\n read_only boolean NOT NULL DEFAULT false,\n created_at timestamptz NOT NULL DEFAULT now(),\n updated_at timestamptz NOT NULL DEFAULT now(),\n updated_by text NOT NULL,\n PRIMARY KEY(team_id),\n CHECK(team_id ~ '^[A-Za-z0-9_-]{1,128}$' AND lower(team_id)<>'robot_library'),\n CHECK(length(btrim(team_name)) BETWEEN 1 AND 256),\n CHECK(workbench.valid_team_members(members)),\n CHECK(updated_at>=created_at),\n CHECK(length(btrim(updated_by)) BETWEEN 1 AND 128)\n)",
    "COMMENT ON TABLE workbench.team_workspaces IS 'team_workspaces — Workbench V2.4 authoritative team workspaces'",
    "COMMENT ON COLUMN workbench.team_workspaces.team_id IS 'text PK; 是; 官網原始唯一 ID；不再建立 workspace UUID; 唯一外部識別；避免重複 workspace ID'",
    "COMMENT ON COLUMN workbench.team_workspaces.team_name IS 'text; 是; 隊伍名稱; 列表與切換顯示'",
    "COMMENT ON COLUMN workbench.team_workspaces.members IS 'jsonb; 是; [{nt,username}]；小型整組匯入名單，NT 正規化且去重; 成員授權資料，現況整組匯入'",
    "COMMENT ON COLUMN workbench.team_workspaces.read_only IS 'boolean DEFAULT false; 是; 普通成員唯讀，管理員例外; 隊伍可寫的唯一權威旗標'",
    "COMMENT ON COLUMN workbench.team_workspaces.created_at IS 'timestamptz DEFAULT now(); 是; 建立時間，UTC instant; 建立時間；不與狀態變更時間混用'",
    "COMMENT ON COLUMN workbench.team_workspaces.updated_at IS 'timestamptz DEFAULT now(); 是; 應用業務或執行狀態最近更新；GC 純技術清理不刷新; 最後業務/執行轉移；刪除稽核及 GC 選取依據'",
    "COMMENT ON COLUMN workbench.team_workspaces.updated_by IS 'text; 是; 實際更新 NT 或 service actor; 最後實際更新 actor；保留更新人稽核'",
    'CREATE TABLE workbench.user_roles (\n nt text NOT NULL,\n role text NOT NULL,\n priority smallint NOT NULL,\n created_at timestamptz NOT NULL DEFAULT now(),\n updated_at timestamptz NOT NULL DEFAULT now(),\n updated_by text NOT NULL,\n PRIMARY KEY(nt),\n CHECK(role = \'admin\'),\n CHECK(priority IN (0,1)),\n CHECK(length(nt) BETWEEN 1 AND 128 AND nt=btrim(nt)),\n CHECK(updated_at>=created_at),\n CHECK(length(btrim(updated_by)) BETWEEN 1 AND 128)\n)',
    "COMMENT ON TABLE workbench.user_roles IS 'user_roles — Workbench V2.4 authoritative user roles'",
    "COMMENT ON COLUMN workbench.user_roles.nt IS 'text PK; 是; SSO NT，canonical; SSO 主體、角色查詢鍵'",
    "COMMENT ON COLUMN workbench.user_roles.role IS 'text CHECK (admin); 必填; 角色名稱 admin；無列即普通使用者'",
    "COMMENT ON COLUMN workbench.user_roles.priority IS 'smallint CHECK (0,1); 必填; 0 超級管理員；1 普通管理員；授權時與 role 一起核對'",
    "COMMENT ON COLUMN workbench.user_roles.created_at IS 'timestamptz DEFAULT now(); 是; 建立時間，UTC instant; 建立時間；不與狀態變更時間混用'",
    "COMMENT ON COLUMN workbench.user_roles.updated_at IS 'timestamptz DEFAULT now(); 是; 應用業務或執行狀態最近更新；GC 純技術清理不刷新; 最後業務/執行轉移；刪除稽核及 GC 選取依據'",
    "COMMENT ON COLUMN workbench.user_roles.updated_by IS 'text; 是; 實際更新 NT 或 service actor; 最後實際更新 actor；保留更新人稽核'",
    "CREATE TABLE workbench.generation_jobs (\n id uuid NOT NULL,\n team_id text NOT NULL,\n request_id uuid NOT NULL,\n request_fingerprint text NOT NULL,\n source_type text NOT NULL,\n name text NOT NULL,\n input_payload jsonb NOT NULL,\n input_state text NOT NULL,\n created_by text NOT NULL,\n created_at timestamptz NOT NULL DEFAULT now(),\n updated_at timestamptz NOT NULL DEFAULT now(),\n updated_by text NOT NULL,\n PRIMARY KEY(id),\n FOREIGN KEY(team_id) REFERENCES workbench.team_workspaces(team_id),\n UNIQUE(team_id,created_by,request_id),\n CHECK(request_fingerprint ~ '^[a-f0-9]{64}$'),\n CHECK(source_type IN ('image','video','text')),\n CHECK(input_state IN ('pending','ready','deleting','deleted')),\n CHECK(name LIKE 'SINGLE-%' AND length(btrim(substr(name,8))) BETWEEN 1 AND 128),\n CHECK(jsonb_typeof(input_payload)='object'),\n CHECK(input_state NOT IN ('ready','deleting') OR CASE WHEN source_type='text' THEN coalesce(jsonb_typeof(input_payload->'prompt')='string' AND length(btrim(input_payload->>'prompt')) BETWEEN 1 AND 32000,false) ELSE coalesce(input_payload ?& ARRAY['bucket','mediaKey','selectionKey','mediaSha256','selectionSha256'] AND workbench.safe_key(input_payload->>'mediaKey') AND workbench.safe_key(input_payload->>'selectionKey') AND input_payload->>'mediaKey'<>input_payload->>'selectionKey' AND input_payload->>'mediaSha256' ~ '^[a-f0-9]{64}$' AND input_payload->>'selectionSha256' ~ '^[a-f0-9]{64}$',false) END),\n CHECK(updated_at>=created_at),\n CHECK(length(btrim(updated_by)) BETWEEN 1 AND 128)\n)",
    "COMMENT ON TABLE workbench.generation_jobs IS 'generation_jobs — Workbench V2.4 authoritative generation jobs'",
    "COMMENT ON COLUMN workbench.generation_jobs.id IS 'uuid PK; 是; Job 識別，與瀏覽器 requestId 不同; 穩定業務 ID，多次正式執行共同 FK'",
    "COMMENT ON COLUMN workbench.generation_jobs.team_id IS 'text FK; 是; team_workspaces.team_id; Job 安全邊界及查詢索引'",
    "COMMENT ON COLUMN workbench.generation_jobs.request_id IS 'uuid; 是; 前端邏輯提交 UUID；同一重試沿用; FE 同一提交重送去重，不是 Job PK'",
    "COMMENT ON COLUMN workbench.generation_jobs.request_fingerprint IS 'text; 是; 後端計算初次提交 canonical 內容指紋；前端不計算，防同 ID 不同輸入; 同 UUID 異內容拒絕，輸入尚未完成時也有證據'",
    "COMMENT ON COLUMN workbench.generation_jobs.source_type IS 'text CHECK; 是; image / video / text; Image/Video 與 Text 路由、限流、查詢'",
    "COMMENT ON COLUMN workbench.generation_jobs.name IS 'text; 是; SINGLE- 模型名稱；正規化名稱查重; 生成時保留名稱；後續模型可另行命名'",
    "COMMENT ON COLUMN workbench.generation_jobs.input_payload IS 'jsonb; 是; image/video 對應 bucket/mediaKey/selectionKey 及既定校驗 metadata；text 只存最終 prompt; 重試所需不可變輸入；非對話歷史'",
    "COMMENT ON COLUMN workbench.generation_jobs.input_state IS 'text CHECK; 是; pending / ready / deleting / deleted；不把上傳失敗另複製一個欄位，從 file_ops 查; 控制上傳完成、清理及可否重試，不能從 attempt 成敗推導'",
    "COMMENT ON COLUMN workbench.generation_jobs.created_by IS 'text; 是; 原始提交者 NT; 原始提交者與最新修改人不同'",
    "COMMENT ON COLUMN workbench.generation_jobs.created_at IS 'timestamptz DEFAULT now(); 是; 建立時間，UTC instant; 建立時間；不與狀態變更時間混用'",
    "COMMENT ON COLUMN workbench.generation_jobs.updated_at IS 'timestamptz DEFAULT now(); 是; 應用業務或執行狀態最近更新；GC 純技術清理不刷新; 最後業務/執行轉移；刪除稽核及 GC 選取依據'",
    "COMMENT ON COLUMN workbench.generation_jobs.updated_by IS 'text; 是; 實際更新 NT 或 service actor; 最後實際更新 actor；保留更新人稽核'",
    "CREATE TABLE workbench.job_execute_log (\n id uuid NOT NULL,\n job_id uuid NOT NULL,\n attempt_no integer NOT NULL,\n created_by text NOT NULL,\n state text NOT NULL,\n error_code text,\n error_message text,\n due_at timestamptz,\n lease_token uuid,\n lease_until timestamptz,\n admission_worker_id uuid,\n admitted_at timestamptz,\n released_at timestamptz,\n dispatch_id uuid,\n dispatch_deadline timestamptz,\n execution_id uuid,\n claimed_at timestamptz,\n dispatch_retry_count integer NOT NULL DEFAULT 0,\n busy_since timestamptz,\n last_busy_at timestamptz,\n execute_fingerprint text,\n callback_receipt jsonb NOT NULL DEFAULT '{}'::jsonb,\n reserved_output_keys jsonb,\n created_at timestamptz NOT NULL DEFAULT now(),\n updated_at timestamptz NOT NULL DEFAULT now(),\n updated_by text NOT NULL,\n PRIMARY KEY(id),\n FOREIGN KEY(job_id) REFERENCES workbench.generation_jobs(id),\n UNIQUE(job_id,attempt_no),\n CHECK(attempt_no>=1 AND dispatch_retry_count>=0),\n CHECK(state IN ('queued','dispatching','running','verifying','succeeded','failed')),\n CHECK((lease_token IS NULL)=(lease_until IS NULL)),\n CHECK((execution_id IS NULL)=(claimed_at IS NULL)),\n CHECK((state IN ('succeeded','failed'))=(due_at IS NULL)),\n CHECK((admission_worker_id IS NULL)=(admitted_at IS NULL)),\n CHECK(released_at IS NULL OR admitted_at IS NOT NULL AND released_at>=admitted_at),\n CHECK(execute_fingerprint IS NULL OR execute_fingerprint ~ '^[a-f0-9]{64}$'),\n CHECK(jsonb_typeof(callback_receipt)='object' AND octet_length(callback_receipt::text)<=262144),\n CHECK(reserved_output_keys IS NULL OR jsonb_typeof(reserved_output_keys)='object'),\n CHECK(error_code IS NULL OR length(error_code)<=64),\n CHECK(error_message IS NULL OR length(error_message)<=512),\n CHECK(updated_at>=created_at),\n CHECK(length(btrim(updated_by)) BETWEEN 1 AND 128)\n)",
    "COMMENT ON TABLE workbench.job_execute_log IS 'job_execute_log — Workbench V2.4 authoritative job execute log'",
    "COMMENT ON COLUMN workbench.job_execute_log.id IS 'uuid PK; 是; AI requestId；首次後端 UUID，人工重試使用該次前端命令 UUID；scope 檢查; 對外 requestId 與本地 attempt 主鍵合一'",
    "COMMENT ON COLUMN workbench.job_execute_log.job_id IS 'uuid FK; 是; generation_jobs.id；隊伍沿此關聯取得; 關聯來源、權限、名稱，不另複製 team_id'",
    "COMMENT ON COLUMN workbench.job_execute_log.attempt_no IS 'integer >= 1; 是; 同一 Job 第幾次正式執行；不設累計上限; 正式人工 retry 次序，不用掃描計數'",
    "COMMENT ON COLUMN workbench.job_execute_log.created_by IS 'text; 是; 該次正式執行的原始提交／人工重試者; 本次執行發起人，可能不同於 Job 建立人'",
    "COMMENT ON COLUMN workbench.job_execute_log.state IS 'text CHECK; 是; queued / dispatching / running / verifying / succeeded / failed; 六態為內部調度權威'",
    "COMMENT ON COLUMN workbench.job_execute_log.error_code IS 'text NULL; 否; 已知業務失敗代碼；非 GC 錯誤; 機器可判斷與分流，不能由文字安全推導'",
    "COMMENT ON COLUMN workbench.job_execute_log.error_message IS 'text NULL; 否; 使用者可見失敗原因，英文；限長; 人可讀英文提示，不能由 error code 全面推導'",
    "COMMENT ON COLUMN workbench.job_execute_log.due_at IS 'timestamptz NULL; 否; 下次可派送或核對；首次 now，終態 NULL; 退避和異常對帳同一排程索引；非 deadline'",
    "COMMENT ON COLUMN workbench.job_execute_log.lease_token IS 'uuid NULL; 否; 每次 Worker 領取或接管時 uuid4()；同 Worker 重領亦不同，防舊操作寫入; 單次認領 CAS，非 Worker ID；舊 token 作廢'",
    "COMMENT ON COLUMN workbench.job_execute_log.lease_until IS 'timestamptz NULL; 否; PG clock + 240 秒，heartbeat 30 秒續租；只保護本平台操作，不代表 AI 停止; 本地工作恢復時間，不代表 AI 停止'",
    "COMMENT ON COLUMN workbench.job_execute_log.admission_worker_id IS 'uuid NULL; 否; Worker 程序啟動時 uuid4()，以程序實例計算 quota；與領取 token 不同; 並發名額歸屬；改為 UUID 型別，命名含 _id 表識別'",
    "COMMENT ON COLUMN workbench.job_execute_log.admitted_at IS 'timestamptz NULL; 否; 取得生成額度時間; 原子占用生成額度的時間證據'",
    "COMMENT ON COLUMN workbench.job_execute_log.released_at IS 'timestamptz NULL; 否; AI 真正釋放生成資源時填值；不能以 HTTP 接受代替; 真正釋放時間；不能由 running/verifying state 推斷'",
    "COMMENT ON COLUMN workbench.job_execute_log.dispatch_id IS 'uuid NULL; 否; 每次新 dispatch epoch；既有 V2.4 欄位; 目前派送 epoch，舊分發不可 claim'",
    "COMMENT ON COLUMN workbench.job_execute_log.dispatch_deadline IS 'timestamptz NULL; 否; 派送時 PG clock + 45 秒；只限制尚未授權的新 claim，並非整個任務到期日; 未授權 epoch 撤銷窗口，不等於 lease'",
    "COMMENT ON COLUMN workbench.job_execute_log.execution_id IS 'uuid NULL; 否; AI 端 uuid4() 生成真正獲准執行的實例 ID；claim 確認後不可任意換; AI 授權實例 ID，與派送 ID 不同'",
    "COMMENT ON COLUMN workbench.job_execute_log.claimed_at IS 'timestamptz NULL; 否; AI claim 時間；判斷失聯及近期待執行占用; 成功授權、失聯對帳和近期 grant 判斷'",
    "COMMENT ON COLUMN workbench.job_execute_log.dispatch_retry_count IS 'integer DEFAULT 0; 是; 自動重派次數；退避計算，不是正式 attempt_no; 退避重派次數；不混正式 attempt_no'",
    "COMMENT ON COLUMN workbench.job_execute_log.busy_since IS 'timestamptz NULL; 否; 連續 Busy 的第一時間，判斷是否開來源冷卻; 連續 Busy 時長；超觀察窗重置'",
    "COMMENT ON COLUMN workbench.job_execute_log.last_busy_at IS 'timestamptz NULL; 否; 上次 Busy，判斷是否同一連續區間; 近期跨 Job Busy 證據；不同於起始時間'",
    "COMMENT ON COLUMN workbench.job_execute_log.execute_fingerprint IS 'text NULL; 否; 既有 provider claim requestSha256；發送前持久化，獨立於前端 fingerprint; 外部 claim requestSha256 比對，非前端 fingerprint'",
    "COMMENT ON COLUMN workbench.job_execute_log.callback_receipt IS 'jsonb DEFAULT ''{}''; 是; 有限事件 digest、ack、權威終態 payload；防重／晚到，清理標記；不保存完整請求歷史; 回調摘要、ACK、終態證據，防重及對帳'",
    "COMMENT ON COLUMN workbench.job_execute_log.reserved_output_keys IS 'jsonb NULL; 否; 預先分配 bucket/modelKey/views/receiptKey → 允許寫入的儲存位置，未驗證非 manifest；不改 V2.4 output wire schema; 預留可寫 key，尚未驗證，不能替代真實 manifest'",
    "COMMENT ON COLUMN workbench.job_execute_log.created_at IS 'timestamptz DEFAULT now(); 是; 建立時間，UTC instant; 建立時間；不與狀態變更時間混用'",
    "COMMENT ON COLUMN workbench.job_execute_log.updated_at IS 'timestamptz DEFAULT now(); 是; 應用業務或執行狀態最近更新；GC 純技術清理不刷新; 最後業務/執行轉移；刪除稽核及 GC 選取依據'",
    "COMMENT ON COLUMN workbench.job_execute_log.updated_by IS 'text; 是; 實際更新 NT 或 service actor; 最後實際更新 actor；保留更新人稽核'",
    "CREATE TABLE workbench.job_runtime_config (\n scope text NOT NULL,\n max_active integer NOT NULL,\n worker_max_active integer,\n admission_open boolean NOT NULL DEFAULT true,\n cooldown_until timestamptz,\n created_at timestamptz NOT NULL DEFAULT now(),\n updated_at timestamptz NOT NULL DEFAULT now(),\n updated_by text NOT NULL,\n PRIMARY KEY(scope),\n CHECK(scope IN ('global','image_video','text')),\n CHECK(max_active BETWEEN 0 AND 10000),\n CHECK((scope='image_video')=(worker_max_active IS NOT NULL)),\n CHECK(worker_max_active IS NULL OR worker_max_active BETWEEN 0 AND 1000),\n CHECK(updated_at>=created_at),\n CHECK(length(btrim(updated_by)) BETWEEN 1 AND 128)\n)",
    "COMMENT ON TABLE workbench.job_runtime_config IS 'job_runtime_config — Workbench V2.4 authoritative job runtime config'",
    "COMMENT ON COLUMN workbench.job_runtime_config.scope IS 'text PK CHECK; 是; global / image_video / text; global/image_video/text 的唯一設定鍵'",
    "COMMENT ON COLUMN workbench.job_runtime_config.max_active IS 'integer >= 0; 是; 該 scope 最大同時 AI 執行數；0 停派; 全域／來源同時執行數限額'",
    "COMMENT ON COLUMN workbench.job_runtime_config.worker_max_active IS 'integer NULL; 否; Image Worker 本地上限；global/text 不適用則 NULL; Image Worker 自身配額；Text/全域不需'",
    "COMMENT ON COLUMN workbench.job_runtime_config.admission_open IS 'boolean DEFAULT true; 是; 暫停新派送且保留原設定上限，與 max_active=0 的容量設置分開; 維運停派而保留容量配置，非重複 flag'",
    "COMMENT ON COLUMN workbench.job_runtime_config.cooldown_until IS 'timestamptz NULL; 否; 連續 Busy 後來源冷卻時間；不代表任務失敗; 跨 Pod 持久 Busy 冷卻，不可用單次 due_at 代替'",
    "COMMENT ON COLUMN workbench.job_runtime_config.created_at IS 'timestamptz DEFAULT now(); 是; 建立時間，UTC instant; 建立時間；不與狀態變更時間混用'",
    "COMMENT ON COLUMN workbench.job_runtime_config.updated_at IS 'timestamptz DEFAULT now(); 是; 應用業務或執行狀態最近更新；GC 純技術清理不刷新; 最後業務/執行轉移；刪除稽核及 GC 選取依據'",
    "COMMENT ON COLUMN workbench.job_runtime_config.updated_by IS 'text; 是; 實際更新 NT 或 service actor; 最後實際更新 actor；保留更新人稽核'",
    "CREATE TABLE workbench.assets (\n id uuid NOT NULL,\n attempt_id uuid,\n name text NOT NULL,\n source text NOT NULL,\n kind text NOT NULL,\n format text NOT NULL,\n bucket text NOT NULL,\n file_manifest jsonb,\n model_properties jsonb NOT NULL DEFAULT '{}'::jsonb,\n state text NOT NULL,\n is_deleted boolean NOT NULL DEFAULT false,\n is_competition_registered boolean NOT NULL DEFAULT false,\n revision bigint NOT NULL DEFAULT 0,\n created_by text NOT NULL,\n created_at timestamptz NOT NULL DEFAULT now(),\n updated_at timestamptz NOT NULL DEFAULT now(),\n updated_by text NOT NULL,\n PRIMARY KEY(id),\n UNIQUE(attempt_id),\n FOREIGN KEY(attempt_id) REFERENCES workbench.job_execute_log(id),\n CHECK(source IN ('ai','upload','assembly')),\n CHECK((source='ai')=(attempt_id IS NOT NULL)),\n CHECK(kind IN ('single','assembly')),\n CHECK(format IN ('glb','urdf','zip','7z','assembly_json')),\n CHECK(source<>'ai' OR kind='single'), CHECK(source<>'assembly' OR (kind='assembly' AND format='assembly_json')), CHECK(format<>'assembly_json' OR source='assembly'),\n CHECK(state IN ('staging','pending_review','saved','discarded')),\n CHECK(NOT is_deleted OR state='saved'),\n CHECK(NOT is_competition_registered OR state='saved' AND kind='assembly' AND NOT is_deleted),\n CHECK(state NOT IN ('saved','pending_review') OR file_manifest IS NOT NULL),\n CHECK(file_manifest IS NULL OR workbench.valid_v24_manifest(file_manifest,format)),\n CHECK(jsonb_typeof(model_properties)='object'),\n CHECK(revision>=0),\n CHECK(length(btrim(name)) BETWEEN 1 AND 137),\n CHECK(length(bucket) BETWEEN 3 AND 63),\n CHECK(updated_at>=created_at),\n CHECK(length(btrim(updated_by)) BETWEEN 1 AND 128)\n)",
    "COMMENT ON TABLE workbench.assets IS 'assets — Workbench V2.4 authoritative assets'",
    "COMMENT ON COLUMN workbench.assets.id IS 'uuid PK; 是; 資產識別; 穩定資產識別'",
    "COMMENT ON COLUMN workbench.assets.attempt_id IS 'uuid NULL UNIQUE FK; 否; AI 產出來源 job_execute_log.id；upload/assembly 可空; 唯一 AI 產出關聯， upload/assembly 不適用'",
    "COMMENT ON COLUMN workbench.assets.name IS 'text; 是; 模型／組裝名稱；隊伍內唯一有效名稱; 搜尋、顯示、隊伍有效名稱查重'",
    "COMMENT ON COLUMN workbench.assets.source IS 'text CHECK; 是; ai / upload / assembly; 來源決定業務操作；不等同組裝 kind'",
    "COMMENT ON COLUMN workbench.assets.kind IS 'text CHECK; 是; single / assembly; single/assembly 決定編輯與參賽能力'",
    "COMMENT ON COLUMN workbench.assets.format IS 'text CHECK; 是; 沿用 glb / urdf / zip / 7z / assembly_json 及既有規則; 載入器路由與驗證／查詢，不靠副檔名猜內容'",
    "COMMENT ON COLUMN workbench.assets.bucket IS 'text; 是; MinIO bucket，與 key 分存; 與 key 分存符合上游協議及 object lookup'",
    "COMMENT ON COLUMN workbench.assets.file_manifest IS 'jsonb NULL; 否; 已驗證模型、視角、依賴、extras 的精確 object key；staging 可空; 唯一已確認完整 MinIO 內容指標'",
    "COMMENT ON COLUMN workbench.assets.model_properties IS 'jsonb DEFAULT ''{}''; 是; 同一模型的 dimensionsMm/baseDimensionsMm、scaleXYZ、jointPreset、rig 等既有 typed metadata；同交易保存; 載入與保存所需模型 aggregate，合併原三欄'",
    "COMMENT ON COLUMN workbench.assets.state IS 'text CHECK; 是; staging / pending_review / saved / discarded；staging 不是編輯草稿; 建立／審閱／已儲存／未採用的業務生命週期'",
    "COMMENT ON COLUMN workbench.assets.is_deleted IS 'boolean NOT NULL DEFAULT false; 是; 已保存資產的獨立邏輯刪除旗標；保留 state、完整 manifest、關聯與全部檔案，暫無 purge; 頁面邏輯刪除，與業務狀態正交且不得 purge'",
    "COMMENT ON COLUMN workbench.assets.is_competition_registered IS 'boolean DEFAULT false; 是; 預設 false；僅 saved assembly 在官網確認正式報名成功才設 true；凍結作品；不等於已保存; 權威官網確認的作品凍結，不是 saved 狀態'",
    "COMMENT ON COLUMN workbench.assets.revision IS 'bigint DEFAULT 0; 是; CAS token，非使用者版本歷史; 多人保存 CAS；時間戳不足以穩定充當 revision'",
    "COMMENT ON COLUMN workbench.assets.created_by IS 'text; 是; 模型建立者; 資產創建者，非最後修改人'",
    "COMMENT ON COLUMN workbench.assets.created_at IS 'timestamptz DEFAULT now(); 是; 建立時間，UTC instant; 建立時間；不與狀態變更時間混用'",
    "COMMENT ON COLUMN workbench.assets.updated_at IS 'timestamptz DEFAULT now(); 是; 應用業務或執行狀態最近更新；GC 純技術清理不刷新; 最後業務/執行轉移；刪除稽核及 GC 選取依據'",
    "COMMENT ON COLUMN workbench.assets.updated_by IS 'text; 是; 實際更新 NT 或 service actor; 最後實際更新 actor；保留更新人稽核'",
    'CREATE TABLE workbench.team_assets (\n team_id text NOT NULL,\n asset_id uuid NOT NULL,\n created_at timestamptz NOT NULL DEFAULT now(),\n updated_at timestamptz NOT NULL DEFAULT now(),\n updated_by text NOT NULL,\n PRIMARY KEY(team_id,asset_id),\n UNIQUE(asset_id),\n FOREIGN KEY(team_id) REFERENCES workbench.team_workspaces(team_id),\n FOREIGN KEY(asset_id) REFERENCES workbench.assets(id),\n CHECK(updated_at>=created_at),\n CHECK(length(btrim(updated_by)) BETWEEN 1 AND 128)\n)',
    "COMMENT ON TABLE workbench.team_assets IS 'team_assets — Workbench V2.4 authoritative team assets'",
    "COMMENT ON COLUMN workbench.team_assets.team_id IS 'text PK FK; 是; team_workspaces.team_id; 隊伍關聯端'",
    "COMMENT ON COLUMN workbench.team_assets.asset_id IS 'uuid PK FK UNIQUE; 是; assets.id；複合主鍵及 UNIQUE(asset_id) 保持一對多; 資產關聯端，目前 UNIQUE 限制單 owner'",
    "COMMENT ON COLUMN workbench.team_assets.created_at IS 'timestamptz DEFAULT now(); 是; 建立時間，UTC instant; 建立時間；不與狀態變更時間混用'",
    "COMMENT ON COLUMN workbench.team_assets.updated_at IS 'timestamptz DEFAULT now(); 是; 應用業務或執行狀態最近更新；GC 純技術清理不刷新; 最後業務/執行轉移；刪除稽核及 GC 選取依據'",
    "COMMENT ON COLUMN workbench.team_assets.updated_by IS 'text; 是; 實際更新 NT 或 service actor; 最後實際更新 actor；保留更新人稽核'",
    "CREATE TABLE workbench.file_ops (\n id uuid NOT NULL,\n target_type text NOT NULL,\n target_id uuid NOT NULL,\n request_id uuid,\n requested_by text NOT NULL,\n request_fingerprint text,\n expected_revision bigint,\n state text NOT NULL,\n bucket text NOT NULL,\n candidate_prefix text,\n cleanup_keys jsonb NOT NULL DEFAULT '[]'::jsonb,\n error_code text,\n error_message text,\n created_at timestamptz NOT NULL DEFAULT now(),\n updated_at timestamptz NOT NULL DEFAULT now(),\n updated_by text NOT NULL,\n PRIMARY KEY(id),\n CHECK(target_type IN ('asset','library_asset','job_input','job_output')),\n CHECK(state IN ('writing','committed','failed')),\n CHECK(expected_revision IS NULL OR expected_revision>=0),\n CHECK(length(bucket) BETWEEN 3 AND 63),\n CHECK(candidate_prefix IS NULL OR workbench.safe_key(rtrim(candidate_prefix,'/'))),\n CHECK(workbench.valid_cleanup_keys(cleanup_keys)),\n CHECK(target_type NOT IN ('asset','library_asset') OR (request_id IS NULL)=(request_fingerprint IS NULL)),\n CHECK(request_fingerprint IS NULL OR request_fingerprint ~ '^[a-f0-9]{64}$'),\n CHECK(error_code IS NULL OR length(error_code)<=64),\n CHECK(error_message IS NULL OR length(error_message)<=512),\n CHECK(updated_at>=created_at),\n CHECK(length(btrim(updated_by)) BETWEEN 1 AND 128)\n)",
    "COMMENT ON TABLE workbench.file_ops IS 'file_ops — Workbench V2.4 authoritative file ops'",
    "COMMENT ON COLUMN workbench.file_ops.id IS 'uuid PK; 是; 檔案作業識別; 持久作業 ID、候選路徑關聯'",
    "COMMENT ON COLUMN workbench.file_ops.target_type IS 'text CHECK; 是; asset / library_asset / job_input / job_output；最後一類指生成輸出 attempt 的清理責任，不是額外表; 多型對象類型，取代多個可空 FK'",
    "COMMENT ON COLUMN workbench.file_ops.target_id IS 'uuid; 是; 依 target_type 指向相應 ID；服務在同交易檢查對象存在與權限; 多型對象 ID，與 target_type 合用'",
    "COMMENT ON COLUMN workbench.file_ops.request_id IS 'uuid NULL; 否; 使用者明確點擊上傳/保存 UUID；job 衍生作業沿用 Job/attempt 的唯一身份，避免重複存; 資產命令重送識別，衍生 job 作業不重複'",
    "COMMENT ON COLUMN workbench.file_ops.requested_by IS 'text; 是; 提交此作業者；背景工作用 service actor; 命令原始請求人，防重及授權，非更新人'",
    "COMMENT ON COLUMN workbench.file_ops.request_fingerprint IS 'text NULL; 否; 僅資產上傳/保存的命令內容指紋；job 衍生作業不重複; 相同 UUID 異內容拒絕，Job 衍生作業不重複'",
    "COMMENT ON COLUMN workbench.file_ops.expected_revision IS 'bigint NULL; 否; 覆寫時預期 revision；首次 create 或純 GC 用 NULL; 覆寫 CAS 前置條件，create/純 GC 不需'",
    "COMMENT ON COLUMN workbench.file_ops.state IS 'text CHECK; 是; writing / committed / failed；committed 代表檔案指標與 DB commit，不等於公開發布; 已提交寫入的生命週期，非資產發布狀態'",
    "COMMENT ON COLUMN workbench.file_ops.bucket IS 'text; 是; 實際 MinIO bucket，不改 provider 契約; 實際候選／待刪檔案 bucket；不猜 owner 目前 bucket'",
    "COMMENT ON COLUMN workbench.file_ops.candidate_prefix IS 'text NULL; 否; 本次候選檔案不可重用的路徑／fence；純 GC 無候選; 物理嘗試唯一命名與 stale writer fence'",
    "COMMENT ON COLUMN workbench.file_ops.cleanup_keys IS 'jsonb DEFAULT ''[]''; 是; 精確 object keys；不是 recursive prefix，一次性待清理集合; 精確退休 keys，避免掃全 bucket，清完逐項移除'",
    "COMMENT ON COLUMN workbench.file_ops.error_code IS 'text NULL; 否; 檔案業務作業失敗代碼，不存 GC error; 業務寫入失敗的機器碼；非維運 GC'",
    "COMMENT ON COLUMN workbench.file_ops.error_message IS 'text NULL; 否; 使用者可見原因，不存 GC error; 使用者可見失敗理由；非維運 GC'",
    "COMMENT ON COLUMN workbench.file_ops.created_at IS 'timestamptz DEFAULT now(); 是; 建立時間，UTC instant; 建立時間；不與狀態變更時間混用'",
    "COMMENT ON COLUMN workbench.file_ops.updated_at IS 'timestamptz DEFAULT now(); 是; 應用業務或執行狀態最近更新；GC 純技術清理不刷新; 最後業務/執行轉移；刪除稽核及 GC 選取依據'",
    "COMMENT ON COLUMN workbench.file_ops.updated_by IS 'text; 是; 實際更新 NT 或 service actor; 最後實際更新 actor；保留更新人稽核'",
    "CREATE TABLE workbench.common_configs (\n id uuid NOT NULL,\n config_group text NOT NULL,\n config_key text NOT NULL,\n config_value jsonb NOT NULL,\n sort_order integer NOT NULL DEFAULT 0,\n is_active boolean NOT NULL DEFAULT true,\n created_at timestamptz NOT NULL DEFAULT now(),\n updated_at timestamptz NOT NULL DEFAULT now(),\n updated_by text NOT NULL,\n PRIMARY KEY(id),\n UNIQUE(config_group,config_key),\n UNIQUE(id,config_group),\n CHECK(config_group IN ('vendor','category','workbench_policy','maintenance','job_policy')),\n CHECK(config_key ~ '^[a-z0-9][a-z0-9_-]{0,127}$'),\n CHECK(config_group NOT IN ('vendor','category') OR jsonb_typeof(config_value)='string' AND length(btrim(config_value#>>'{}')) BETWEEN 1 AND 256),\n CHECK(updated_at>=created_at),\n CHECK(length(btrim(updated_by)) BETWEEN 1 AND 128)\n)",
    "COMMENT ON TABLE workbench.common_configs IS 'common_configs — Workbench V2.4 authoritative common configs'",
    "COMMENT ON COLUMN workbench.common_configs.id IS 'uuid PK; 是; 配置項識別; 穩定 FK 字典身份，key 不用重複到引用表'",
    "COMMENT ON COLUMN workbench.common_configs.config_group IS 'text; 是; vendor / category / workbench_policy / maintenance / job_policy; 區分廠商、分類及業務政策'",
    "COMMENT ON COLUMN workbench.common_configs.config_key IS 'text; 是; 組內唯一穩定 key/slug；不因顯示名稱變更而改; 組內唯一 key，可新增配置列而非欄'",
    "COMMENT ON COLUMN workbench.common_configs.config_value IS 'jsonb; 是; 按 group/key 嚴格型別驗證；字典名稱或數值等，不存 secrets; 依 key 的型別化值，如字串/數值/布林'",
    "COMMENT ON COLUMN workbench.common_configs.sort_order IS 'integer DEFAULT 0; 是; 字典/UI 顯示排序; UI 有序呈現（非名稱字母排序）'",
    "COMMENT ON COLUMN workbench.common_configs.is_active IS 'boolean DEFAULT true; 是; 停用後不能新引用，既有引用有效; 停用不再新引用，原 FK 仍有效'",
    "COMMENT ON COLUMN workbench.common_configs.created_at IS 'timestamptz DEFAULT now(); 是; 建立時間，UTC instant; 建立時間；不與狀態變更時間混用'",
    "COMMENT ON COLUMN workbench.common_configs.updated_at IS 'timestamptz DEFAULT now(); 是; 應用業務或執行狀態最近更新；GC 純技術清理不刷新; 最後業務/執行轉移；刪除稽核及 GC 選取依據'",
    "COMMENT ON COLUMN workbench.common_configs.updated_by IS 'text; 是; 實際更新 NT 或 service actor; 最後實際更新 actor；保留更新人稽核'",
    "CREATE TABLE workbench.robot_library_assets (\n id uuid NOT NULL,\n vendor_id uuid NOT NULL,\n category_id uuid NOT NULL,\n vendor_group text GENERATED ALWAYS AS ('vendor'::text) STORED,\n category_group text GENERATED ALWAYS AS ('category'::text) STORED,\n name text NOT NULL,\n format text NOT NULL,\n reference_url text,\n bucket text NOT NULL,\n file_manifest jsonb,\n status text NOT NULL,\n is_deleted boolean NOT NULL DEFAULT false,\n revision bigint NOT NULL DEFAULT 0,\n created_by text NOT NULL,\n created_at timestamptz NOT NULL DEFAULT now(),\n updated_at timestamptz NOT NULL DEFAULT now(),\n updated_by text NOT NULL,\n PRIMARY KEY(id),\n FOREIGN KEY(vendor_id,vendor_group) REFERENCES workbench.common_configs(id,config_group),\n FOREIGN KEY(category_id,category_group) REFERENCES workbench.common_configs(id,config_group),\n CHECK(format IN ('glb','urdf','zip','7z')),\n CHECK(status IN ('staging','failed','unlisted','published')),\n CHECK(status NOT IN ('unlisted','published') OR file_manifest IS NOT NULL),\n CHECK(file_manifest IS NULL OR workbench.valid_v24_manifest(file_manifest,format)),\n CHECK(NOT is_deleted OR status IN ('unlisted','published')),\n CHECK(revision>=0),\n CHECK(reference_url IS NULL OR length(reference_url)<=2048 AND reference_url ~ '^https?://'),\n CHECK(length(btrim(name)) BETWEEN 1 AND 256),\n CHECK(length(bucket) BETWEEN 3 AND 63),\n CHECK(updated_at>=created_at),\n CHECK(length(btrim(updated_by)) BETWEEN 1 AND 128)\n)",
    "COMMENT ON TABLE workbench.robot_library_assets IS 'robot_library_assets — Workbench V2.4 authoritative robot library assets'",
    "COMMENT ON COLUMN workbench.robot_library_assets.id IS 'uuid PK; 是; 共享模型 ID; 共享資產獨立 ID'",
    "COMMENT ON COLUMN workbench.robot_library_assets.vendor_id IS 'uuid FK; 是; common_configs 中 vendor ID; 廠商字典 FK、計數、遠端聯動'",
    "COMMENT ON COLUMN workbench.robot_library_assets.category_id IS 'uuid FK; 是; common_configs 中 category ID; 分類字典 FK，與廠商獨立'",
    "COMMENT ON COLUMN workbench.robot_library_assets.vendor_group IS 'text GENERATED; 系統產生; 常值 vendor；typed 複合 FK，非手動維護; generated 常量：typed FK 防錯類引用，非人工重複'",
    "COMMENT ON COLUMN workbench.robot_library_assets.category_group IS 'text GENERATED; 系統產生; 常值 category；typed 複合 FK，非手動維護; generated 常量：typed FK 防錯類引用，非人工重複'",
    "COMMENT ON COLUMN workbench.robot_library_assets.name IS 'text; 是; 共享模型名稱; 查詢、顯示及資產識別'",
    "COMMENT ON COLUMN workbench.robot_library_assets.format IS 'text CHECK; 是; glb / urdf / zip / 7z；不任意擴充現有 allowlist; 解析器與現有格式限制，不能只靠文件名'",
    "COMMENT ON COLUMN workbench.robot_library_assets.reference_url IS 'text NULL; 否; 原廠公開介紹 HTTP(S) link; 原廠選型外部連結業務需求'",
    "COMMENT ON COLUMN workbench.robot_library_assets.bucket IS 'text; 是; 實際 bucket; 對象存儲定位，與 key 分存'",
    "COMMENT ON COLUMN workbench.robot_library_assets.file_manifest IS 'jsonb NULL; 否; 驗證後模型＋真實視角及依賴; 完整模型、七圖、依賴，存儲權威'",
    "COMMENT ON COLUMN workbench.robot_library_assets.status IS 'text CHECK; 是; staging / failed / unlisted / published; 上傳、失敗、未公開、公開；不混刪除 flag'",
    "COMMENT ON COLUMN workbench.robot_library_assets.is_deleted IS 'boolean NOT NULL DEFAULT false; 是; 庫資產邏輯刪除；保留 status、完整 manifest、關聯及檔案，暫無 purge; 保留原 status，全量 Admin 收集，禁止 purge'",
    "COMMENT ON COLUMN workbench.robot_library_assets.revision IS 'bigint DEFAULT 0; 是; CAS token，非歷史; Admin 編輯及發布競態 CAS'",
    "COMMENT ON COLUMN workbench.robot_library_assets.created_by IS 'text; 是; 上傳者 NT; 上傳原始身份，不等同發布/更新人'",
    "COMMENT ON COLUMN workbench.robot_library_assets.created_at IS 'timestamptz DEFAULT now(); 是; 建立時間，UTC instant; 建立時間；不與狀態變更時間混用'",
    "COMMENT ON COLUMN workbench.robot_library_assets.updated_at IS 'timestamptz DEFAULT now(); 是; 應用業務或執行狀態最近更新；GC 純技術清理不刷新; 最後業務/執行轉移；刪除稽核及 GC 選取依據'",
    "COMMENT ON COLUMN workbench.robot_library_assets.updated_by IS 'text; 是; 實際更新 NT 或 service actor; 最後實際更新 actor；保留更新人稽核'",
)

INDEXES = (
    "CREATE INDEX team_members_v24 ON workbench.team_workspaces USING gin(members jsonb_path_ops)",
    "CREATE INDEX job_page_v24 ON workbench.generation_jobs(team_id,created_at DESC,id DESC)",
    "CREATE UNIQUE INDEX attempt_active_v24 ON workbench.job_execute_log(job_id) WHERE state NOT IN ('succeeded','failed')",
    "CREATE UNIQUE INDEX dispatch_unique_v24 ON workbench.job_execute_log(dispatch_id) WHERE dispatch_id IS NOT NULL",
    "CREATE UNIQUE INDEX execution_unique_v24 ON workbench.job_execute_log(execution_id) WHERE execution_id IS NOT NULL",
    "CREATE INDEX attempt_due_v24 ON workbench.job_execute_log(state,due_at,id) WHERE state NOT IN ('succeeded','failed')",
    "CREATE INDEX attempt_lease_v24 ON workbench.job_execute_log(lease_until) WHERE lease_until IS NOT NULL",
    "CREATE INDEX attempt_permit_v24 ON workbench.job_execute_log(admission_worker_id,job_id) WHERE admitted_at IS NOT NULL AND released_at IS NULL",
    "CREATE INDEX asset_page_v24 ON workbench.assets(updated_at DESC,id DESC) WHERE state='saved' AND NOT is_deleted",
    "CREATE UNIQUE INDEX file_writing_v24 ON workbench.file_ops(target_type,target_id) WHERE state='writing'",
    "CREATE UNIQUE INDEX file_request_v24 ON workbench.file_ops(target_type,target_id,requested_by,request_id) WHERE request_id IS NOT NULL",
    "CREATE INDEX file_cleanup_v24 ON workbench.file_ops(updated_at,id) WHERE cleanup_keys<>'[]'::jsonb",
    "CREATE INDEX file_stale_v24 ON workbench.file_ops(updated_at,id) WHERE state='writing'",
    "CREATE INDEX file_target_v24 ON workbench.file_ops(target_type,target_id)",
    "CREATE INDEX library_facet_v24 ON workbench.robot_library_assets(category_id,vendor_id,created_at DESC,id DESC) WHERE status='published' AND NOT is_deleted",
    "CREATE INDEX library_vendor_v24 ON workbench.robot_library_assets(vendor_id,created_at DESC,id DESC) WHERE status='published' AND NOT is_deleted",
)

# Conservative preflight: no active compute or writes, no unexpanded prefix cleanup,
# no ambiguous competition/deletion status. Operators must resolve these under the old
# release or explicitly reconcile against authoritative records before changing columns.
BLOCKERS = {
    "active generation": """SELECT 1 FROM workbench.job_execute_log
        WHERE finished_at IS NULL OR (admitted_at IS NOT NULL AND released_at IS NULL)""",
    "active input": """SELECT 1 FROM workbench.generation_jobs
        WHERE input_state IN ('uploading','deleting')""",
    "unsettled asset": """SELECT 1 FROM workbench.assets WHERE state='staging'
        OR creation_owner IS NOT NULL OR retired_creations<>'[]'::jsonb""",
    "unsettled library": """SELECT 1 FROM workbench.robot_library_assets
        WHERE creation_state='staging' OR creation_owner IS NOT NULL OR retired_creations<>'[]'::jsonb
        OR deleted_at IS NOT NULL""",
    "unsettled file operation": """SELECT 1 FROM workbench.asset_write_ops
        WHERE finished_at IS NULL OR (gc_after IS NOT NULL AND gc_done_at IS NULL)""",
    "ambiguous competition": """SELECT 1 FROM workbench.assets
        WHERE published_ref IS NOT NULL OR NOT editable""",
    "ambiguous deleted asset": """SELECT 1 FROM workbench.assets
        WHERE deleted_at IS NOT NULL AND (state<>'saved' OR file_manifest IS NULL)""",
    "unmapped common config": """SELECT 1 FROM workbench.common_configs
        WHERE config_group NOT IN ('vendor','category','workbench_policy','maintenance','job_policy') AND NOT (config_group='workshop_policy' AND config_key='read_only')""",
    "case-normalized member collision": """SELECT 1 FROM workbench.team_workspaces w
      CROSS JOIN LATERAL jsonb_array_elements(w.members) m GROUP BY w.id,lower(m->>'nt')
      HAVING count(*)>1""",
    "case-normalized admin collision": """SELECT 1 FROM workbench.user_roles GROUP BY lower(nt) HAVING count(*)>1""",
    "divergent legacy job policy": """SELECT 1 FROM workbench.job_runtime_config
      HAVING count(DISTINCT (busy_base_seconds,busy_max_seconds,busy_alert_seconds,
      busy_cooldown_seconds,reconcile_after_seconds,reconcile_interval_seconds))>1""",
    "unresolved failed input bucket": """SELECT 1 FROM workbench.generation_jobs
      WHERE input_state='upload_failed' AND NOT (input_payload ? 'bucket')""",
    "active cut": """SELECT 1 FROM workbench.surface_cut_intents WHERE expires_at>clock_timestamp()""",
}

COPY = (
    """INSERT INTO workbench.team_workspaces
    SELECT official_team_id,team_name,(SELECT coalesce(jsonb_agg(jsonb_set(m,'{nt}',to_jsonb(lower(m->>'nt'))) ORDER BY m->>'nt'),'[]'::jsonb) FROM jsonb_array_elements(members) m),read_only,
      coalesce(create_time,update_time),update_time,coalesce(update_nt,'migration:unknown')
    FROM workbench_archive_0013.team_workspaces""",
    """INSERT INTO workbench.user_roles (nt,role,priority,created_at,updated_at,updated_by)
    SELECT lower(nt),'admin',role,create_time,update_time,update_nt FROM workbench_archive_0013.user_roles""",
    """INSERT INTO workbench.generation_jobs
    SELECT j.id,w.official_team_id,j.request_id,j.request_fingerprint,j.source_type,j.name,j.input_payload,
      CASE WHEN j.input_state='upload_failed' THEN 'pending' ELSE j.input_state END,
      j.created_by,j.created_at,j.updated_at,'migration:legacy-actor-unknown'
    FROM workbench_archive_0013.generation_jobs j JOIN workbench_archive_0013.team_workspaces w ON w.id=j.workspace_id""",
    """INSERT INTO workbench.job_execute_log
    SELECT e.id,e.job_id,e.attempt_no,e.requested_by,e.state,e.error_code,e.error_message,
      NULL,NULL,NULL,e.admission_worker,e.admitted_at,e.released_at,e.dispatch_id,e.dispatch_deadline,
      e.execution_id,e.claimed_at,e.dispatch_retry_count,e.busy_since,e.last_busy_at,e.execute_fingerprint,
      e.callback_state||jsonb_build_object('legacyRetry',jsonb_build_object('requestId',e.request_id,
      'requestFingerprint',e.request_fingerprint,'acceptedSnapshot',e.accepted_snapshot)),
      CASE WHEN a.id IS NULL THEN NULL ELSE jsonb_build_object('bucket',a.bucket,'modelKey',a.model_key,
      'views',a.preview_keys,'receiptKey',e.receipt_key) END,
      e.created_at,greatest(e.created_at,e.finished_at),'migration:legacy-actor-unknown'
    FROM workbench_archive_0013.job_execute_log e
    LEFT JOIN workbench_archive_0013.assets a ON a.attempt_id=e.id""",
    """INSERT INTO workbench.job_runtime_config
    SELECT scope,max_active,CASE WHEN scope='image_video' THEN worker_max_active ELSE NULL END,
      admission_open,cooldown_until,updated_at,updated_at,updated_by
    FROM workbench_archive_0013.job_runtime_config""",
    """INSERT INTO workbench.assets
    SELECT id,attempt_id,name,source,kind,format,bucket,
      CASE WHEN file_manifest IS NULL THEN NULL ELSE jsonb_build_object(
      'model',file_manifest->'model','views',file_manifest-'model','extras',extra_files,
      'dependencies',assembly_dependencies) END,
      (coalesce(dimensions,'{}'::jsonb)-'dimensions_mm')||CASE WHEN dimensions ? 'dimensions_mm' AND NOT dimensions ? 'dimensionsMm' THEN jsonb_build_object('dimensionsMm',dimensions->'dimensions_mm') ELSE '{}'::jsonb END||jsonb_build_object('scaleXYZ',scale_xyz,'jointPreset',joint_preset),
      state,deleted_at IS NOT NULL,false,revision,created_by,created_at,updated_at,
      coalesce(deleted_by,last_mutation_actor,created_by)
    FROM workbench_archive_0013.assets""",
    """INSERT INTO workbench.team_assets
    SELECT w.official_team_id,a.id,a.created_at,a.created_at,a.created_by
    FROM workbench_archive_0013.assets a JOIN workbench_archive_0013.team_workspaces w ON w.id=a.workspace_id""",
    """INSERT INTO workbench.file_ops
    SELECT o.id,'asset',o.asset_id,o.request_id,o.requested_by,o.request_fingerprint,
      o.previous_revision,CASE WHEN o.state='done' THEN 'committed' ELSE 'failed' END,a.bucket,
      o.staging_map->>'prefix','[]'::jsonb,o.error_code,o.error_message,o.created_at,o.updated_at,o.requested_by
    FROM workbench_archive_0013.asset_write_ops o JOIN workbench_archive_0013.assets a ON a.id=o.asset_id""",
    """INSERT INTO workbench.common_configs
    SELECT id,CASE WHEN config_group='workshop_policy' THEN 'workbench_policy' ELSE config_group END, CASE WHEN config_group='workshop_policy' THEN 'global_read_only' ELSE config_key END,CASE WHEN config_group='workshop_policy' THEN value_json->'readOnly' WHEN config_group IN ('vendor','category')
      THEN value_json->'displayName' ELSE value_json END,0,deleted_at IS NULL,created_at,updated_at,updated_by
    FROM workbench_archive_0013.common_configs""",
    """INSERT INTO workbench.robot_library_assets
    (id,vendor_id,category_id,name,format,reference_url,bucket,file_manifest,status,is_deleted,
    revision,created_by,created_at,updated_at,updated_by)
    SELECT id,vendor_id,category_id,name,format,reference_url,bucket,
      CASE WHEN file_manifest IS NULL THEN NULL ELSE jsonb_build_object('model',file_manifest->'model',
      'views',file_manifest-'model','extras',extra_files,'dependencies','[]'::jsonb) END,
      CASE WHEN creation_state='ready' THEN CASE WHEN visible THEN 'published' ELSE 'unlisted' END
      ELSE creation_state END,false,revision,created_by,created_at,updated_at,
      coalesce(last_mutation_actor,visibility_changed_by,created_by)
    FROM workbench_archive_0013.robot_library_assets""",
    # Preserve upload/creation replay keys as file operations and no cleanup candidate implicitly.
    """INSERT INTO workbench.file_ops
    SELECT gen_random_uuid(),'asset',id,creation_request_id,created_by,creation_fingerprint,NULL,
      CASE WHEN creation_error_code IS NULL THEN 'committed' ELSE 'failed' END,bucket,NULL,
      '[]'::jsonb,creation_error_code,creation_error_message,created_at,updated_at,created_by
    FROM workbench_archive_0013.assets WHERE creation_request_id IS NOT NULL""",
    """INSERT INTO workbench.file_ops
    SELECT gen_random_uuid(),'library_asset',id,creation_request_id,created_by,creation_fingerprint,NULL,
      CASE WHEN creation_error_code IS NULL THEN 'committed' ELSE 'failed' END,bucket,NULL,
      '[]'::jsonb,creation_error_code,creation_error_message,created_at,updated_at,created_by
    FROM workbench_archive_0013.robot_library_assets WHERE creation_request_id IS NOT NULL""",
    """INSERT INTO workbench.file_ops
    SELECT gen_random_uuid(),'job_input',id,NULL,created_by,NULL,NULL,'failed',
      input_payload->>'bucket',NULL,'[]'::jsonb,upload_error_code,upload_error_message,
      created_at,updated_at,created_by FROM workbench_archive_0013.generation_jobs
      WHERE input_state='upload_failed'""",
)


def upgrade():
    db = op.get_bind()
    db.exec_driver_sql("LOCK TABLE " + ",".join("workbench."+t for t in OLD_TABLES)
                       + " IN ACCESS EXCLUSIVE MODE")
    if db.exec_driver_sql("SELECT to_regnamespace('workbench_archive_0013') IS NOT NULL").scalar():
        raise RuntimeError("Existing migration staging namespace; inspect before continuing.")
    for reason, query in BLOCKERS.items():
        if db.exec_driver_sql(f"SELECT EXISTS({query})").scalar():
            raise RuntimeError(f"Workbench schema cutover requires reconciliation: {reason}.")
    populated = any(db.exec_driver_sql(f"SELECT EXISTS(SELECT 1 FROM workbench.{t})").scalar()
                    for t in OLD_TABLES if t not in ("job_runtime_config", "common_configs")) or db.exec_driver_sql("""SELECT EXISTS(SELECT 1 FROM workbench.common_configs WHERE NOT (config_group='workshop_policy' AND config_key='read_only' AND value_json='{"readOnly":false}'::jsonb AND created_by='bootstrap' AND updated_by='bootstrap'))""").scalar()
    if populated and not (os.getenv("WORKBENCH_SCHEMA_BACKUP_CONFIRMED") == "1"
                          and os.getenv("WORKBENCH_SCHEMA_DRAIN_CONFIRMED") == "1"
                          and os.getenv("WORKBENCH_SCHEMA_BACKUP_REF", "").strip()):
        raise RuntimeError("Verify external backup and drained writers before populated cutover.")
    db.exec_driver_sql("CREATE SCHEMA " + ARCHIVE)
    db.exec_driver_sql("REVOKE ALL ON SCHEMA " + ARCHIVE + " FROM PUBLIC")
    for t in OLD_TABLES:
        db.exec_driver_sql(f"ALTER TABLE workbench.{t} SET SCHEMA {ARCHIVE}")
    for statement in HELPERS + STATEMENTS + INDEXES + COPY:
        db.exec_driver_sql(statement)
    for table in ("team_workspaces", "user_roles", "generation_jobs", "job_execute_log",
                  "job_runtime_config", "assets", "common_configs", "robot_library_assets"):
        n = db.exec_driver_sql(f"SELECT count(*) FROM workbench.{table}").scalar()
        old_n = db.exec_driver_sql(f"SELECT count(*) FROM {ARCHIVE}.{table}").scalar()
        if n != old_n:
            raise RuntimeError(f"Copy count mismatch: {table}")
    if db.exec_driver_sql("SELECT count(*) FROM workbench.team_assets").scalar() != db.exec_driver_sql(
        "SELECT count(*) FROM workbench.assets").scalar():
        raise RuntimeError("Owner mapping incomplete.")
    # Preserve existing dynamic business policies; seed only approved defaults.
    db.exec_driver_sql("""INSERT INTO workbench.common_configs
      (id,config_group,config_key,config_value,updated_by)
      SELECT gen_random_uuid(),'job_policy',k,to_jsonb(v),'migration:policy'
      FROM workbench_archive_0013.job_runtime_config r
      CROSS JOIN LATERAL (VALUES ('busy_base_seconds',r.busy_base_seconds),
      ('busy_max_seconds',r.busy_max_seconds),('busy_alert_seconds',r.busy_alert_seconds),
      ('busy_cooldown_seconds',r.busy_cooldown_seconds),('reconcile_after_seconds',r.reconcile_after_seconds),
      ('reconcile_interval_seconds',r.reconcile_interval_seconds)) p(k,v)
      WHERE r.scope='global' ON CONFLICT(config_group,config_key) DO NOTHING""")
    db.exec_driver_sql("""INSERT INTO workbench.common_configs
      (id,config_group,config_key,config_value,updated_by)
      SELECT gen_random_uuid(),'maintenance',k,v,'migration:policy' FROM (VALUES
      ('gc_run_time','"00:00"'::jsonb),('orphan_grace_hours','24'::jsonb),
      ('receipt_retention_days','30'::jsonb),('discarded_retention_days','90'::jsonb),
      ('job_input_retry_hours','24'::jsonb)) p(k,v)
      ON CONFLICT(config_group,config_key) DO NOTHING""")
    db.exec_driver_sql("""CREATE FUNCTION workbench.canonical_members(v jsonb) RETURNS boolean
      LANGUAGE sql IMMUTABLE STRICT SET search_path=pg_catalog AS $$
      SELECT CASE WHEN jsonb_typeof(v)='array' THEN NOT EXISTS(
        SELECT 1 FROM jsonb_array_elements(v) m WHERE m->>'nt'<>lower(m->>'nt')) ELSE false END $$""")
    db.exec_driver_sql("ALTER TABLE workbench.team_workspaces ADD CHECK(workbench.canonical_members(members))")
    db.exec_driver_sql("ALTER TABLE workbench.user_roles ADD CHECK(nt=lower(nt))")
    db.exec_driver_sql("""ALTER TABLE workbench.common_configs ADD CHECK(
       (config_group<>'workbench_policy' OR config_key<>'global_read_only' OR jsonb_typeof(config_value)='boolean')
       AND (config_group<>'job_policy' OR jsonb_typeof(config_value)='number'))""")
    db.exec_driver_sql("""CREATE FUNCTION workbench.reject_owner_change() RETURNS trigger
      LANGUAGE plpgsql SET search_path=pg_catalog AS $$
      BEGIN
        IF TG_TABLE_NAME='team_assets' THEN
          IF OLD.team_id<>NEW.team_id OR OLD.asset_id<>NEW.asset_id THEN
            RAISE EXCEPTION 'asset owner is immutable' USING ERRCODE='23514'; END IF;
        ELSIF OLD.team_id<>NEW.team_id THEN
          RAISE EXCEPTION 'job owner is immutable' USING ERRCODE='23514'; END IF;
        RETURN NEW;
      END $$""")
    db.exec_driver_sql("""CREATE TRIGGER asset_owner_immutable BEFORE UPDATE ON workbench.team_assets
      FOR EACH ROW EXECUTE FUNCTION workbench.reject_owner_change()""")
    db.exec_driver_sql("""CREATE TRIGGER job_owner_immutable BEFORE UPDATE ON workbench.generation_jobs
      FOR EACH ROW EXECUTE FUNCTION workbench.reject_owner_change()""")
    # Cross-row AI ownership is checked at commit time.
    db.exec_driver_sql("""CREATE FUNCTION workbench.check_asset_owner() RETURNS trigger
      LANGUAGE plpgsql SET search_path=pg_catalog AS $$
      DECLARE aid uuid; owner_id text; actual text;
      BEGIN
        IF TG_TABLE_NAME='assets' THEN aid:=NEW.id;
        ELSIF TG_OP='DELETE' THEN aid:=OLD.asset_id;
        ELSE aid:=NEW.asset_id; END IF;
        IF NOT EXISTS(SELECT 1 FROM workbench.assets WHERE id=aid) THEN RETURN NULL; END IF;
        SELECT team_id INTO owner_id FROM workbench.team_assets WHERE asset_id=aid;
        IF owner_id IS NULL THEN RAISE EXCEPTION 'asset owner missing' USING ERRCODE='23514'; END IF;
        SELECT j.team_id INTO actual FROM workbench.assets a JOIN workbench.job_execute_log e
          ON e.id=a.attempt_id JOIN workbench.generation_jobs j ON j.id=e.job_id WHERE a.id=aid;
        IF actual IS NOT NULL AND actual<>owner_id THEN
          RAISE EXCEPTION 'asset owner does not match generation team' USING ERRCODE='23514'; END IF;
        RETURN NULL;
      END $$""")
    db.exec_driver_sql("""CREATE CONSTRAINT TRIGGER asset_owner_v24 AFTER INSERT OR UPDATE ON workbench.assets
      DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION workbench.check_asset_owner()""")
    db.exec_driver_sql("""CREATE CONSTRAINT TRIGGER team_asset_owner_v24 AFTER INSERT OR UPDATE OR DELETE ON workbench.team_assets
      DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION workbench.check_asset_owner()""")

    # Keep no backup schema. RESTRICT is intentional: external dependencies
    # abort the whole transaction rather than cascading into unrelated objects.
    db.exec_driver_sql("DROP TABLE " + ",".join(f"{ARCHIVE}.{t}" for t in OLD_TABLES) + " RESTRICT")
    db.exec_driver_sql("DROP SCHEMA " + ARCHIVE + " RESTRICT")


def downgrade():
    raise RuntimeError("Restore the verified pre-cutover database backup; destructive downgrade is prohibited.")
