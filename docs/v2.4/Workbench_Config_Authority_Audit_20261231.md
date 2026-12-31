# Workbench 配置單一來源稽核（2026-12-31）

## 業務配置由 PG 及 API 決定

資料表 `workbench.common_configs` 及 `workbench.job_runtime_config`。Migration 0023 將 12 個正式 Job 政策值移至 3 個 scope 的 8 個欄位，既有值原樣搬移；前置互動兩項移至 workbench_policy。0022 把原有廠商連結聚合為單列 links；0024 移除多圖開關（預設標準能力）、移除舊 job_policy 分組，限制欄位只能維護在其適用 scope；如出現未知舊配置則中止遷移供 DBA 核對，不靜默刪除。舊正式與退役 job_policy 已刪除，無雙重來源。Migration 0021 以 ON CONFLICT DO NOTHING seed 30 個業務變數和 3 個容量 scope（加上原有 15 個外部連結），既有 DBA 值及停用狀態保留。修改 `config_value`（JSONB 數字或 MIME array），一併更新 `updated_at` 和 `updated_by`；有效既有 DBA 修改不覆寫；0021 僅將仍標記 `migration:runtime_policies` 的舊 900 秒 Text 遷移預設更新為 1800 秒，新 claim 才使用、不新增 CRUD、無需 Web/API 重啟。進入生成頁讀現行 `POST /api/workbench/v1/access/context`；資料無效則明確阻擋對應操作。此表列的是 migration 預設，不聲稱公司 DB 實際值。0021 與 0020 均為 forward-only；不能把分開的 DBA 設定無損折回舊的共用設定，拒絕 Alembic downgrade。

| 資料範圍 | group / key | 初始值 | API／前端行為 |
|---|---|---|---|
| 每張原圖大小 | workbench_policy / image_max_mb | 10 MB | mediaLimits.imageMaxBytes |
| 原影片大小 | workbench_policy / video_max_mb | 200 MB | mediaLimits.videoMaxBytes |
| 原影片長度 | workbench_policy / video_max_seconds | 180 s | mediaLimits.videoMaxSeconds；本地 metadata 先驗 |
| 多圖張數 | workbench_policy / multi_image_max_count | 16 | features.multiImageMaxImages；合計 bytes 由後端計算回傳 |
| 原圖 MIME | workbench_policy / image_file_types | ["image/jpeg","image/png"] | mediaLimits.imageFileTypes；API 提供 alias、前端選檔提示及真實 MIME 檢查 |
| 原影片 MIME | workbench_policy / video_file_types | ["video/mp4","video/webm"] | mediaLimits.videoFileTypes；API 提供 alias、前端檢查 |
| 裁切開關 | workbench_policy / surface_edit_enabled | true / migration seed | DB、所需簽章能力與權限；前端無覆蓋能力 |
| PromptCheck | workbench_policy / prompt_check_timeout_seconds | 300 s | runtimeLimits.promptCheckTimeoutMs = (DB + 90s) × 1000 |
| Editor frame/open | workbench_policy / editor_frame_timeout_seconds | 60 s | runtimeLimits.editorFrameTimeoutMs = (DB + 15s) × 1000 |
| Editor save/import/library upload | workbench_policy / editor_save_timeout_seconds | 90 s | runtimeLimits.editorSaveTimeoutMs = (DB + 150s) × 1000 |
| 互動 BUSY | workbench_policy / interactive_retry_base_seconds | 10 s | mediaLimits.interactiveRetryBaseSeconds；三次按 1/2/3 倍快照 |
| Image/Video 正式重派上限 | job_runtime_config image_video / max_dispatch_retries | 3 次 | 未取得 claim 的派送；初次不計入；0 不重試 |
| Text 正式重派上限 | job_runtime_config text / max_dispatch_retries | 1 次 | 未取得 claim 的派送；初次不計入；0 不重試 |
| Image/Video 退避基數 | job_runtime_config image_video / dispatch_retry_base_seconds | 30 s | 第 n 次重試 base × n |
| Text 退避基數 | job_runtime_config text / dispatch_retry_base_seconds | 60 s | 第 n 次重試 base × n |
| Image/Video 退避上限 | job_runtime_config image_video / dispatch_retry_max_seconds | 90 s | 正式退避上限 |
| Text 退避上限 | job_runtime_config text / dispatch_retry_max_seconds | 60 s | 正式退避上限 |
| 持續忙碌告警門檻 | job_runtime_config global / busy_alert_seconds | 300 s | Worker 判斷來源持續 BUSY 的時間窗口 |
| 忙碌來源冷卻時間 | job_runtime_config global / busy_cooldown_seconds | 60 s | 持續 BUSY 後暫不派送該來源 |
| Image/Video 正式生成截止 | job_runtime_config image_video / generation_timeout_seconds | 600 s | claim 授權起算，非排隊時間 |
| Text 正式生成截止 | job_runtime_config text / generation_timeout_seconds | 1800 s | claim 授權起算，非 PromptCheck |
| 交付與驗證截止 | job_runtime_config global / delivery_timeout_seconds | 120 s | 結果交付／驗證的獨立期限 |
| 最終對帳寬限 | job_runtime_config global / reconcile_grace_seconds | 60 s | 處理截止後最後一次對帳；非無限等待 |
| 每日 GC 時刻 | maintenance / gc_run_time | "00:00" | 每日執行一次，HH:MM |
| 孤兒清理安全期 | maintenance / orphan_grace_hours | 24 h | 精確無引用候選鍵安全等待 |
| Job 輸入重試留存 | maintenance / job_input_retry_hours | 24 h | 保護失敗可重試輸入的留存期 |
| Receipt 留存 | maintenance / receipt_retention_days | 30 d | 收據與對帳保留 |
| 廢棄資產留存 | maintenance / discarded_retention_days | 90 d | 已廢棄候選保留；不等於邏輯刪除已保存資產 |
| 全站唯讀 | workbench_policy / global_read_only | false | 角色與隊伍權限由後端整合，管理員依既定規則 |
| 容量 | job_runtime_config scope=global/image_video/text | 4 / 2 / 2 | max_active 全域／來源並發；worker_max_active=2 僅 Image Worker；admission_open=true；cooldown_until 為運行狀態 |
| 已退役 | 舊 job_policy 共用重試及對帳 key | 移除 | 0023 將有效值遷移後刪除舊列；現行只讀 scoped runtime |
| 系統狀態（非人工配置） | maintenance / gc_last_success_date | 首次成功後寫入 | 不預填成功日期，由 GC 維護 |
| Library 廠商／分類及外部連結 | vendor / category / robot_library_link/links | 字典、單列有序連結陣列 | 後端查詢與有效狀態；前端直接渲染 |

## 本次消除的第二套限制

- 前端不再用 20 MB／200 MB／180s／16 張／整百萬 bytes 驗證已由後端解析的政策值，也不再用硬寫 100MiB 重算多圖 aggregate。
- 前端不再固定 PNG/JPEG/MP4/WebM 的業務 picker 和提示文字；正規化後的 MIME 按 API 的已啟用清單。未知解碼器不會憑 DB 值獲得能力。
- PromptCheck 舊 Web 環境變數及 390s 固定前端等待移除；editor 原 45s（短於 API 預設60s）和 save/import/upload 固定240s 改採 API 有效 transport；互動退避不再從 Web 環境變數覆蓋 DB。
- 多圖已從 API/Worker 完整移除 DB/env feature gate；標準能力與單圖使用同一派發，工作區權限與 DB 媒體政策仍適用。純展示 demo 是隔離合成 fixture，不是正式限制來源。

## 保留的實際能力邊界（不屬第二套業務政策）

Image2CAD Provider A 依既有協議，最多 20 MB/張原圖、200 MB/180 秒影片、2–16 張照片，原件 bundle 100 MiB；解碼像素、PTS 及真正 MP4/WebM/PNG/JPEG 可解碼性是獨立資源／完整性條件。此處是實際 provider 能力，不能只修改資料列就提高上限或加入 HEIC/MOV；擴充需共同修改／驗收 Provider。正式 Workbench 僅接受影片 16 組影格／mask，不收到原影片；影片 MIME/大小/完整時長為瀏覽器前置政策及 Provider 真實解碼邊界，不能謊稱 Workbench 自己對原影片驗證。對單圖／多圖，Workbench 實際解碼原檔驗證 MIME，且提交時重檢配置。已正式接受的任務維持其快照與授權。

外部 OAuth2 Gateway/Ingress 是 transport 物理層，應預配置足夠 headroom 一次，PromptCheck 預設 300s 時 Gateway 至少 360s、完整支援 900s DB 調整範圍時建議 >=960s（OAuth2 fixture 實際 upstream 420s，只驗收預設場景）、Editor save/import/upload 至少覆蓋 450s 有效 transport 預算；非動態 DB 業務計時。不縮減原始支援格式、無新增資料表；0021 增加 nullable remark、0023 增加八個 typed runtime 欄位；無新任意限制。

## DBA 範例

```sql
SELECT config_key, config_value, remark, is_active, updated_at, updated_by
FROM workbench.common_configs
WHERE config_group = 'workbench_policy'
  AND config_key IN ('image_max_mb','video_max_mb','video_max_seconds',
                     'multi_image_max_count','image_file_types','video_file_types')
ORDER BY config_key;

-- Example: choose only PNG; do not change production without the DBA's intent.
UPDATE workbench.common_configs
SET config_value = '["image/png"]'::jsonb,
    updated_at = clock_timestamp(), updated_by = 'operator_nt'
WHERE config_group = 'workbench_policy' AND config_key = 'image_file_types';
```

## 2026-12-31 驗證證據與合併門檻（前次 0021 基準）

- 全新隔離 PostgreSQL migration 0021 及 64 項專項測試通過（真實資料庫、seed、DBA 值保留、source retry、超時、併發、防止重派、重啟、更新政策）。
- 一次重複使用專項資料庫的全套測試有 7 項狀態污染失敗；因此按正式 CI 的新資料庫隔離方式分開驗收。獨立無外部依賴的後端全套 587 passed、48 skipped；跳過的整合項須由真實 PG/MinIO/Render CI 補驗。不把 mock 或 skipped 當成正式供應商測試結果。
- 前端 114 項本地檢查通過；Chromium 實測多圖、影片播放/PTS、即時格式修改、編輯器、BUSY、文字、路由。ERD 125 欄、11 條關係線，HTML 無 JS 錯誤。
- 三倉以同一 fix 分支的精確 commit 進行遠端驗收，API CI 固定前端及 Render SHA。未通過不合併。公司實際 CAD provider 推理／配置調整不由本地 fixture 證明。


### 0025 修訂與五方共同評審

- 最新審查基準：API 42317206、Frontend e0ee1033、Render 3872b4b1，三個精確 fix commit CI 均通過；0025 schema 10 表、134 欄。此處不把舊驗收計數標為最新。
- Runtime scope 遷移前必須驗證 global / image_video / text 三列齊全，否則整個 0023 交易回滾、保留舊配置。每日 GC 缺失、停用或不合法任一排程／保留期配置時不執行物理清理並告警；不以代碼默認縮短留存。gc_last_success_date 是系統狀態，首次可無。
- 新正式 Image/Video/Text 策略由各 scope runtime 唯一控制；排隊頁面同時反映期限／退避政策不可用。已授權的執行仍走固定期限回收。
- 後續修訂必須從新提交重新執行三倉驗收；公司實際服務不可用時明確未驗收。
