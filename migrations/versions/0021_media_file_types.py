"""Seed the complete operator policy baseline and media MIME types.

The deployed decoder contract remains the independent capability boundary.
No table/column or caller-provider wire changes.
"""
from alembic import op

revision = "0021_media_file_types"
down_revision = "0020_runtime_policies"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE workbench.common_configs ADD COLUMN remark text")
    op.execute("COMMENT ON COLUMN workbench.common_configs.remark IS '配置用途、單位、已知能力邊界及維護說明；非執行欄位，不存第二份數值。字典資料可為 NULL。'")
    op.execute("""
        INSERT INTO workbench.common_configs
          (id,config_group,config_key,config_value,updated_by)
        VALUES
          (gen_random_uuid(),'workbench_policy','image_file_types','["image/jpeg","image/png"]'::jsonb,'migration:media_file_types'),
          (gen_random_uuid(),'workbench_policy','video_file_types','["video/mp4","video/webm"]'::jsonb,'migration:media_file_types'),
          (gen_random_uuid(),'workbench_policy','image_max_mb','10'::jsonb,'migration:policy_seed'),
          (gen_random_uuid(),'workbench_policy','video_max_mb','200'::jsonb,'migration:policy_seed'),
          (gen_random_uuid(),'workbench_policy','video_max_seconds','180'::jsonb,'migration:policy_seed'),
          (gen_random_uuid(),'workbench_policy','multi_image_max_count','16'::jsonb,'migration:policy_seed'),
          (gen_random_uuid(),'workbench_policy','global_read_only','false'::jsonb,'migration:policy_seed'),
          (gen_random_uuid(),'workbench_policy','multi_image_enabled','true'::jsonb,'migration:policy_seed'),
          (gen_random_uuid(),'workbench_policy','surface_edit_enabled','true'::jsonb,'migration:policy_seed'),
          (gen_random_uuid(),'workbench_policy','editor_frame_timeout_seconds','60'::jsonb,'migration:policy_seed'),
          (gen_random_uuid(),'workbench_policy','editor_save_timeout_seconds','90'::jsonb,'migration:policy_seed'),
          (gen_random_uuid(),'job_policy','busy_alert_seconds','300'::jsonb,'migration:policy_seed'),
          (gen_random_uuid(),'job_policy','busy_cooldown_seconds','60'::jsonb,'migration:policy_seed'),
          (gen_random_uuid(),'job_policy','image_generation_timeout_seconds','600'::jsonb,'migration:policy_seed'),
          (gen_random_uuid(),'job_policy','text_generation_timeout_seconds','1800'::jsonb,'migration:policy_seed'),
          (gen_random_uuid(),'job_policy','delivery_timeout_seconds','120'::jsonb,'migration:policy_seed'),
          (gen_random_uuid(),'job_policy','reconcile_grace_seconds','60'::jsonb,'migration:policy_seed'),
          (gen_random_uuid(),'job_policy','prompt_check_timeout_seconds','300'::jsonb,'migration:policy_seed'),
          (gen_random_uuid(),'job_policy','interactive_retry_base_seconds','10'::jsonb,'migration:policy_seed'),
          (gen_random_uuid(),'maintenance','gc_run_time','"00:00"'::jsonb,'migration:policy_seed'),
          (gen_random_uuid(),'maintenance','orphan_grace_hours','24'::jsonb,'migration:policy_seed'),
          (gen_random_uuid(),'maintenance','job_input_retry_hours','24'::jsonb,'migration:policy_seed'),
          (gen_random_uuid(),'maintenance','receipt_retention_days','30'::jsonb,'migration:policy_seed'),
          (gen_random_uuid(),'maintenance','discarded_retention_days','90'::jsonb,'migration:policy_seed')
        ON CONFLICT(config_group,config_key) DO NOTHING
    """)
    # Existing shared DBA choices carry forward to Image/Video; Text is a
    # separately approved baseline. Preserve any pre-existing scoped rows.
    op.execute("""
        INSERT INTO workbench.common_configs
          (id,config_group,config_key,config_value,updated_by)
        SELECT gen_random_uuid(),'job_policy',v.key,
               coalesce((SELECT c.config_value FROM workbench.common_configs c
                         WHERE c.config_group='job_policy' AND c.config_key=v.old_key AND c.is_active),
                        v.default_value::jsonb),
               'migration:scoped_dispatch'
        FROM (VALUES
          ('image_video_max_dispatch_retries','max_dispatch_retries','3'),
          ('image_video_dispatch_retry_base_seconds','busy_base_seconds','30'),
          ('image_video_dispatch_retry_max_seconds','busy_max_seconds','90'),
          ('text_max_dispatch_retries',NULL,'1'),
          ('text_dispatch_retry_base_seconds',NULL,'60'),
          ('text_dispatch_retry_max_seconds',NULL,'60')
        ) AS v(key,old_key,default_value)
        ON CONFLICT(config_group,config_key) DO NOTHING
    """)
    op.execute("""
        UPDATE workbench.common_configs
        SET config_value='1800'::jsonb,updated_at=clock_timestamp(),updated_by='migration:scoped_dispatch'
        WHERE config_group='job_policy' AND config_key='text_generation_timeout_seconds'
          AND config_value='900'::jsonb AND updated_by='migration:runtime_policies'
    """)
    op.execute("""
        INSERT INTO workbench.job_runtime_config
          (scope,max_active,worker_max_active,admission_open,updated_by)
        VALUES ('global',4,NULL,true,'migration:policy_seed'),
               ('image_video',2,2,true,'migration:policy_seed'),
               ('text',2,NULL,true,'migration:policy_seed')
        ON CONFLICT(scope) DO NOTHING
    """)
    # These two obsolete scheduling names were migrated from the old
    # scheduler but have no current readers. Keep their historical values,
    # not active knobs; the actual deadline/grace policy is explicit.
    op.execute("""
        UPDATE workbench.common_configs
        SET is_active=false,updated_at=clock_timestamp(),updated_by='migration:retired_reconcile_policy'
        WHERE config_group='job_policy' AND is_active
          AND config_key IN ('reconcile_after_seconds','reconcile_interval_seconds','max_dispatch_retries','busy_base_seconds','busy_max_seconds')
    """)
    op.execute("""
        ALTER TABLE workbench.common_configs ADD CONSTRAINT common_configs_media_file_types_check CHECK (
          CASE WHEN config_group='workbench_policy' AND config_key IN ('image_file_types','video_file_types') THEN
            CASE WHEN jsonb_typeof(config_value)='array' THEN
              CASE WHEN config_key='image_file_types' THEN
                config_value <@ '["image/jpeg","image/png"]'::jsonb AND
                (jsonb_array_length(config_value)=1 OR
                 (jsonb_array_length(config_value)=2 AND config_value @> '["image/jpeg","image/png"]'::jsonb))
              ELSE
                config_value <@ '["video/mp4","video/webm"]'::jsonb AND
                (jsonb_array_length(config_value)=1 OR
                 (jsonb_array_length(config_value)=2 AND config_value @> '["video/mp4","video/webm"]'::jsonb))
              END
            ELSE FALSE END
          ELSE TRUE END
        )
    """)
    op.execute("""
        DO $$ DECLARE description text; BEGIN
          SELECT col_description('workbench.common_configs'::regclass,attnum) INTO description
            FROM pg_attribute WHERE attrelid='workbench.common_configs'::regclass AND attname='config_value';
          EXECUTE format('COMMENT ON COLUMN workbench.common_configs.config_value IS %L',
            coalesce(description,'') || '；image_file_types / video_file_types 為已啟用的 MIME JSON array，別名由 API 提供。image_video_/text_ max_dispatch_retries 為各來源未取得 claim 的自動重試上限，dispatch_retry_base/max_seconds 為各來源退避基數/上限；busy_alert/cooldown_seconds 為共用連續忙碌警報門檻與冷卻；maintenance: gc_run_time=每日清理時間 HH:MM，orphan_grace_hours=孤兒安全期，job_input_retry_hours=輸入可重試留存，receipt_retention_days=收據留存，discarded_retention_days=廢棄資產留存；reconcile_after_seconds/reconcile_interval_seconds 已退役。詳細字典見 Workbench_Config_Authority_Audit_20261231.md。');
        END $$;
    """)
    op.execute("""
        COMMENT ON CONSTRAINT common_configs_media_file_types_check ON workbench.common_configs IS
        'workbench_policy 檔案類型配置為非空、不重複 MIME JSON array：image_file_types=image/jpeg、image/png；video_file_types=video/mp4、video/webm。可選已部署解碼器支援項，不會憑配置新增解碼能力。'
    """)

    remarks = {
        ('workbench_policy', 'global_read_only'): '整个平台业务唯读；布尔值；true 限制普通成员写入，管理員依既有規則。',
        ('workbench_policy', 'image_max_mb'): '原始單圖及多圖每張允許大小；十進 MB（1 MB=1,000,000 bytes）；1–20，20 為 Provider 實際硬邊界。',
        ('workbench_policy', 'video_max_mb'): '原始影片允許大小；十進 MB；1–200，200 為 Provider 實際硬邊界。',
        ('workbench_policy', 'video_max_seconds'): '原始影片最長時間；秒；1–180，180 為現行 Provider 硬邊界；上傳前讀取 metadata。',
        ('workbench_policy', 'multi_image_max_count'): '同一物體不同視角照片張數；2–16；單張與實際 bundle 解碼／容量預算獨立。',
        ('workbench_policy', 'image_file_types'): '原始照片允許的 canonical MIME JSON array；非空、不重複；現行解碼器支持 image/jpeg、image/png。API 回傳副檔名別名。',
        ('workbench_policy', 'video_file_types'): '原始影片允許的 canonical MIME JSON array；非空、不重複；現行解碼器支持 video/mp4、video/webm。API 回傳副檔名別名。',
        ('workbench_policy', 'multi_image_enabled'): '多圖生成業務開關；布尔值；仍須部署實際支援及隊伍權限。',
        ('workbench_policy', 'surface_edit_enabled'): 'GLB 表面裁切業務開關；布尔值；仍須 Render 支援及資產／身分權限。',
        ('workbench_policy', 'editor_frame_timeout_seconds'): 'Editor frame/open 後端處理預算；秒，可小數，1–300；前端 transport 由 API 加裕量返回。',
        ('workbench_policy', 'editor_save_timeout_seconds'): 'Editor save、模型匯入、Library 上傳後端處理預算；秒，可小數，1–300；前端 transport 由 API 加裕量返回。',
        ('job_policy', 'image_generation_timeout_seconds'): 'Image/Video 正式生成處理截止；秒、整數 1–3600；PG claim 後起算，不含排隊；不改既有授權快照。',
        ('job_policy', 'text_generation_timeout_seconds'): 'Text 正式生成處理截止；秒、整數 1–3600；PG claim 後起算，不含排隊或 PromptCheck；不改既有授權快照。',
        ('job_policy', 'image_video_max_dispatch_retries'): 'Image/Video 未取得 claim 的自動重派上限；次、整數 0–10；不含首次派送，0 不重試。',
        ('job_policy', 'image_video_dispatch_retry_base_seconds'): 'Image/Video 正式派送 BUSY／未授權逾期退避基數；秒、整數 1–86400；第 n 次 base×n，不得大於該來源上限。',
        ('job_policy', 'image_video_dispatch_retry_max_seconds'): 'Image/Video 正式退避線性上限；秒、整數 1–86400；尊重較長的 Provider retryAfterSeconds。',
        ('job_policy', 'text_max_dispatch_retries'): 'Text 未取得 claim 的自動重派上限；次、整數 0–10；不含首次派送，0 不重試。',
        ('job_policy', 'text_dispatch_retry_base_seconds'): 'Text 正式派送 BUSY／未授權逾期退避基數；秒、整數 1–86400；第 n 次 base×n，不得大於該來源上限。',
        ('job_policy', 'text_dispatch_retry_max_seconds'): 'Text 正式退避線性上限；秒、整數 1–86400；尊重較長的 Provider retryAfterSeconds。',
        ('job_policy', 'busy_alert_seconds'): '正式生成來源連續忙碌告警判斷窗口；秒、整數 1–86400；非單次退避間隔。',
        ('job_policy', 'busy_cooldown_seconds'): '持續 BUSY 後暫停該來源新派發的時間；秒、整數 1–86400；不終止已授權任務。',
        ('job_policy', 'delivery_timeout_seconds'): '正式生成結果交付／驗證期限；秒、整數 1–3600；新 claim 快照。',
        ('job_policy', 'reconcile_grace_seconds'): '正式生成硬截止後最後對帳寬限；秒、整數 1–300；到期仍無有效 receipt 即平台終止。',
        ('job_policy', 'prompt_check_timeout_seconds'): 'Text 多輪 PromptCheck 處理時限；秒、整數 1–900；不佔正式生成名額；API 派生瀏覽器 transport。',
        ('job_policy', 'interactive_retry_base_seconds'): 'Image/Video 前置分割、傳播、遮罩影片預覽 BUSY 退避基數；秒、整數 1–30；最多三次 Base×1/2/3，非正式生成。',
        ('maintenance', 'gc_run_time'): '每日 GC 執行時刻；Asia/Taipei 當地時間 HH:MM（00:00–23:59）；每日只執行一次。',
        ('maintenance', 'orphan_grace_hours'): '無引用／退休候選檔案清理安全期；小時、整數 1–720；保護正在寫入或重試資料。',
        ('maintenance', 'job_input_retry_hours'): '失敗 Job 可重試原始輸入留存；小時、整數 1–720。',
        ('maintenance', 'receipt_retention_days'): '正式生成 receipt 與對帳記錄留存；日、整數 1–3650。',
        ('maintenance', 'discarded_retention_days'): '明確廢棄生成候選的資料留存；日、整數 1–3650；不含邏輯刪除的正式資產。',
        ('maintenance', 'gc_last_success_date'): '系統狀態：最近完成每日 GC 巡檢的日期；包含部分清理失敗待次日重試；由 GC 更新，非人工配置。',
        ('job_policy', 'max_dispatch_retries'): '已退役的共用重派上限；改用 image_video_max_dispatch_retries 與 text_max_dispatch_retries；不再讀取。',
        ('job_policy', 'busy_base_seconds'): '已退役的共用退避基數；改用各來源 dispatch_retry_base_seconds；不再讀取。',
        ('job_policy', 'busy_max_seconds'): '已退役的共用退避上限；改用各來源 dispatch_retry_max_seconds；不再讀取。',
        ('job_policy', 'reconcile_after_seconds'): '已退役的舊對帳等待；現行以 claim deadline／reconcile_grace_seconds 計算；不再讀取。',
        ('job_policy', 'reconcile_interval_seconds'): '已退役的舊對帳間距；現行固定有界對帳與 Worker 掃描；不再讀取。',
    }
    from sqlalchemy import text
    conn = op.get_bind()
    for (group, key), remark in remarks.items():
        conn.execute(text("""UPDATE workbench.common_configs SET remark=:remark
            WHERE config_group=:group AND config_key=:key AND remark IS NULL"""),
            {"group":group,"key":key,"remark":remark})
    op.execute("""UPDATE workbench.common_configs SET remark='Robot Library 廠商外部產品參考連結；JSON {label,url}，不代表庫內庫存；由 DBA 維護。' WHERE config_group='robot_library_link' AND remark IS NULL""")
    op.execute("""COMMENT ON COLUMN workbench.job_runtime_config.max_active IS '全域／來源最大同時生成數；整數 0–10000；0 停派；不等於 Pod 數。'""")
    op.execute("""COMMENT ON COLUMN workbench.job_runtime_config.worker_max_active IS 'Image/Video Worker 本地同時派發配額；整數 0–1000，只適用 image_video；global/text 為 NULL。'""")
    op.execute("""COMMENT ON COLUMN workbench.job_runtime_config.admission_open IS '布尔值；false 暫停新派發但保留容量設定與既有授權。'""")
    op.execute("""COMMENT ON COLUMN workbench.job_runtime_config.cooldown_until IS '系統狀態，跨 Pod 的來源冷卻完成時間；NULL 無冷卻；非人工維護容量配置。'""")


def downgrade():
    # 0021 retires the shared policy and introduces two independent settings.
    # Reconstructing one shared policy would discard DBA changes. The preceding
    # 0020 migration is also explicitly forward-only.
    raise RuntimeError("Scoped runtime policy migration is forward-only.")
