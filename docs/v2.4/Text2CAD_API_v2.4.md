# Text2CAD 开发接口规范 · V2.4
2026-12-26 ｜ HTTP API v1 ｜ 平台联合开发契约候选（未切换正式服务）

**2026-12-30 平台兜底終止：** 12/30 現行 Workbench 自身終止契約（Image/Video 與 Text 共用）：正式 claim 時以 PG 時鐘固定 generationDeadlineAt，Image/Video 預設 600 秒、Text 1800 秒（PG job_runtime_config 各來源列的 generation_timeout_seconds，新 claim 取快照）；排隊、BUSY、execute HTTP 不計。delivering 不延長期限，最多為 min(原期限, delivering 時間+delivery_timeout_seconds（預設120）)。首次到 deadline 查精確 receipt，缺失／不合法到固定 deadline+reconcile_grace_seconds（預設60） 再查一次（單次讀取整體10秒；Worker 掃描、PG/儲存中斷或重啟可能造成延後）。有效終態依原流程；最終仍無有效 receipt，PG 鎖下原子 failed、釋放 Workbench 邏輯名額、清 lease/due_at、discard staging 資產、記錄 callback_receipt.platformTimeout；GENERATION_TIMEOUT（未 release）或 DELIVERY_TIMEOUT（已 release）。成功回呼後交付驗證另有快照中的 delivery_timeout_seconds（預設 120 秒）。禁止逾時終態後任何 stale callback/claim 更改結果；手動 retry 建立新 attempt 和獨立資產路徑。服務仍應在自己的硬截止停止推理及寫檔，Workbench 兜底僅撤銷平台授權，不能證明遠端物理 GPU/API call 已停止；Image 本地每 Pod 原子鎖，Text 實際 API key 容量節制依 provider。晚到匹配的終態 callback 對舊模型及七視角嘗試即時精確刪除（5 秒預算，失敗以原 file_ops 兜底），無 callback 則每日 GC 依 existing orphan grace 清理並於 receipt retention 窗口重新檢查同一組 keys；逾窗口若晚到 callback 仍可重登。receipt 依既有 retention 保存。無新增表欄位、無外部 wire 變更。

**Provider 強制邊界（需雙方實機驗收）：** 取得 claim grant 前先原子預留真實容量，容量不足回明確未受理 BUSY；只有 grant ACK 才啟動一次。自 grant 後使用單調時鐘執行 Provider 本地配置期限（預設 Image/Video 600s；Text 1800s）；目前 claim ACK 未帶截止時間，Workbench DB 值與 Provider 硬期限需雙方協調，不會自動同步。到截止立即取消可取消的計算、禁止新的推理／LLM 呼叫及後續模型或預覽寫入；無法硬中止的 GPU kernel／外部 API 呼叫仍佔用實體容量直至實際停止，繼續拒絕超量請求，不冒發 delivering／權威 failed。確認計算與寫入不再進行後，依既有 callback/receipt 發 failed（GENERATION_TIMEOUT）；若平台已終止，此回呼只按遲到回呼規則處理，不得翻轉狀態。不得自行重跑已授權的 executionId。Workbench 的邏輯 permit 與 Provider 真實容量是不同層；60 秒後僅由平台有限對帳兜底，不保證遠端硬終止，不新增 wire 欄位。

**2026-12-29 派送終止規則：** 正式生成派送（Image/Video 與 Text 分開配置）：`workbench.job_runtime_config` 按 scope：image_video 的 `max_dispatch_retries=3`、`dispatch_retry_base_seconds=30`、`dispatch_retry_max_seconds=90`；text 為 1/60/60。 僅未取得 PG claim 的 BUSY 或逾期未授權派送可重派；Image/Video 初次加三次最多四次 execute；Text 初次加一次最多兩次 execute，退避預設 30/60/90 秒（image_video `dispatch_retry_base_seconds=30`、`dispatch_retry_max_seconds=90`，線性、無抖動，尊重較長的 retryAfterSeconds；0023 遷移整合至 runtime scope），Worker 空閒掃描每 60 秒。逾限以 DISPATCH_RETRY_EXHAUSTED 終止、原子釋放暫佔名額、失敗 staging 資產不發布；明確不可重試的 HTTP／業務 400/401/403/404/405/413/415/422 未授權時直接 DISPATCH_REJECTED。未授權舊 claim 拒絕；已授權的任何異常不得再次 execute 或提前釋放；僅在固定截止與寬限內核對精確 receipt 或接收權威回呼，最終仍缺有效終態時平台原子撤銷邏輯授權並標失敗。手動 retry 同 Job 新 attempt，自動計數歸零。正常排隊不增加次數；沒有新增表、欄位或外部 wire 變更。

**结论：Text2CAD 复用 Image2CAD V2.4 的 PG 任务、启动授权、异步回调及七视图交付机制，但不复制 GPU 每 Pod 单任务约束。** 文档包含九个 POST 路径：Text2CAD Service 两个私网入口（描述品质检查、生成分发），Workshop Backend 六个浏览器入口与一个内部公共 callback。新任务固定 URDF ZIP，多輪需求引導後明確確認才建立 Job。Text2CAD 無資料庫要求；前端在頁面記憶體保存對話，平台不落 PG，不新增隊列或獨立分發服務。

## 0. V2.3 → V2.4 变更总览

| 项目 | V2.3 | V2.4 推荐 |
|---|---|---|
| 生成 | Text provider factory，旧 receipt adapter | 快速受理，原子 claim，异步 terminal callback；現行 runtime 僅 callback_v24，正式環境需雙方聯調 |
| 模型 | GLB 或 URDF ZIP（历史格式由 options 决定） | 新任务固定 URDF ZIP，不让用户选择格式；真实七 PNG 视角，旧 GLB 资产／已受理任务保留相容 |
| 描述品质 | 无强制检查 | 多輪 PromptCheck 問答／整理／明確確認；只有 Y 且 passed 才建立 Job |
| 容量 | PG 全局/来源/Worker 约束 | Text 仅以 PG 的来源总量为业务容量上限；保留平台 global 安全上限與有界派送，Worker 技术 I/O 有界但不绑定 provider Pod |
| Provider | 独立同事服务；无确认的公开 API | 固定私网 POST contract；不要求 provider PG 或一 Pod 一任务 |
| PG | 九张业务表 | 現行 10 表 / 134 欄；共用 attempt/callback/配額字段。不新增對話或分發表 |

设计原则：最小必要设计，生产级可靠性。只新增对安全、一致性、故障恢复、真实业务有必要的接口或字段；代码与文档、真实测试必须保持一致。

## 1. 模块职责与公共规范
### 1.1 模块定位
用户在 Text2CAD 输入文字（例如“制作一个用于搬运晶圆的双指平行夹爪，具有可调整开合关节”）与模型名称，不选择格式，新任务固定 URDF ZIP（含运动定义及相依 Mesh，可在编辑器调整关节）。前端負責多輪產品引導和 Y 確認；每輪後端驗證 schema、權限並轉送 PromptCheck，通過後另送正式生成請求。旧 GLB 资产和已受理任务继续兼容。用户先验收七张实际渲染 PNG，再储存并尺寸矫正或废弃。生成时绝不把原始档下载/传给浏览器。Text2CAD Service 负责实际生成、命令/模型验证、防止不受信任生成代码逃逸、输出和七视图，自行调度 API key；Workshop 管任务、配额、权限、持久化结果与审核；Render Service 用於平台使用者交互；交付驗收僅檢查檔案結構/完整性，Text2CAD 不需呼叫 Render。

### 1.2 HTTP、路径与调用通道

| 通道 | 调用方 → 接收方 | API | 认证 |
|---|---|---|---|
| B | Text Worker → Text2CAD Service | POST /api/text2cad/v1/generation/execute | 私網 X-API-Key（WORKSHOP_INTERNAL_API_KEY）；不轉發瀏覽器 token |
| B2 | Workshop API → Text2CAD Service | POST /api/text2cad/v1/generation/prompt-check | 私網 X-API-Key（WORKSHOP_INTERNAL_API_KEY）；不公開、不轉發瀏覽器 token |
| C | Browser → Workshop API | POST /api/workbench/v1/job/text-create、list、detail、retry、preview、decide | 官网 Authorization: Bearer；可选 X-Workspace-Id |
| D | Text2CAD → Workshop API | POST /api/workbench/v1/internal/job-callback | 私網 X-API-Key（WORKSHOP_INTERNAL_API_KEY）＋ X-Provider-Source: text；非瀏覽器接口 |

全為 POST，路徑 /api/workbench/v1/{feature}/{function}，參數在 body。C 按官網 Bearer 驗證 actor NT、user_id、姓名及部門 ID/name（前端只送同源 Cookie，OAuth2 Proxy 注入 Authorization Bearer，前端不取得或輸入 token）；本地角色只由 user_roles 決定，隊伍資格只由 team_workspaces.members JSONB 的精確 NT 查得。預設第一個本人隊伍（official_team_id ASC COLLATE C，id tie-break），多隊可切換；無本人隊伍的 Admin 預設第一個可讀隊伍。必須顯式選擇該 workspace（X-Workspace-Id）且核驗當前本地角色世代才可跨隊寫入；role=admin、priority=0/1 不受全站或隊伍唯讀限制，禁止代隊報名。無可用隊伍時只可看 context，其他 C 路由回 HTTP200 code=403，前端不顯示工作台或 Robot Library。內部業務 API 一律使用 HTTP header `X-API-Key`，不使用 WORKER_TOKEN／服務 Bearer，也不以來源 IP/CIDR 作為應用認證。環境變數 `WORKSHOP_ENV=production`（預設）時，密鑰須符合 ASCII `[A-Za-z0-9_-]{32,512}`，正式環境僅有兩個互不相同的值：WORKSHOP_INTERNAL_API_KEY（私網服務共用）與 IMAGE_CAD_BROWSER_API_KEY（公開 A-only）。只有明確 WORKSHOP_ENV=development 才各自允許專屬測試值 test-internal、test-browser 或強密鑰；禁止互換或使用其他弱值。正式密鑰由 Vault 同步的 Kubernetes Secret 或核准的秘密注入機制提供，僅以 secretKeyRef 等引用；不寫入 YAML、公開環境配置、瀏覽器、URL 或日誌。HTTP TLS、固定 Origin、精確路由、NetworkPolicy 與官網身份驗證保持不變。密鑰輪換須在受控維護窗口暫停新任務、排空與協調雙端同時更新後恢復，不聲稱支援雙密鑰重疊。健康探針維持私網、不要求業務密鑰。

B（Worker execute）與 B2（Workshop API PromptCheck）使用固定 TEXT_CAD_URL / TEXT_CAD_PROMPT_CHECK_URL 的私網 HTTPS Origin，伺服器端注入 `X-API-Key: <WORKSHOP_INTERNAL_API_KEY>`；不轉發瀏覽器 Bearer/Cookie。共享 D 回呼必須同時提供 `X-Provider-Source: image_video` 或 `text` 及共同私網密鑰 X-API-Key（WORKSHOP_INTERNAL_API_KEY）。以常數時間核驗共同密鑰，另核驗來源列舉；共同密鑰不識別個別服務，缺失、重複、無效的密鑰或來源回統一 HTTP 403，不解析或執行業務；之後依已驗證來源 wire schema 與 PG 鎖 global→source→job 核對實際 attempt.source_type。不可用 requestId/dispatchId/executionId、Origin、自報來源或源 IP 代替認證。回呼拒絕瀏覽器 Bearer、Cookie、Origin、使用者身份標頭；不信任來源 IP／轉發標頭作為認證，公共 gateway 精確拒絕 D、execute、PromptCheck 與 Render；不使用 /api/workbench/v1/job/* public wildcard。

K8s NetworkPolicy／私網入口只提供網路隔離，必須與應用密鑰認證同時存在；禁止假稱來源 IP 即可信身份。

### 1.3 序列化／幂等／传输
JSON UTF-8、lowerCamelCase、拒绝重复 key/未知字段/NaN/Infinity、无孤立 surrogate 或非法控制字符；语法错误 HTTP400，明确合法语法但业务字段无效 HTTP200/code422。时间 UTC RFC3339（Z）。所有公共操作 UUIDv4，重送同一操作保留 ID，不同操作才换；同 scope/actor/operation/requestId 不同规范输入为409。执行 requestId 等于 job_execute_log.id（一个正式 attempt 一行）；安全重分发换 dispatchId，相同 attempt/请求/输出绑定；provider 本地生成 executionId，授权后不可换。用户重试才产生新 attempt 和输出键。
Worker execute 不可变 SHA256：将 requestId、sourceType、input、output 递归按 ASCII 字段名排序，用无额外空格 JSON，合法非 ASCII 码位直接 UTF-8，双引号/反斜杠/控制字符以 JSON 标准转义，不转义正斜杠，不做 Unicode 重新 normalization；去除 dispatchId。Provider 根据**实际收到的规范 payload**计算相同字节摘要，不再次 trim prompt。使用规范 JSON 的 UTF-8 SHA-256，小写十六进制。Text prompt 允许 Unicode/换行/tab；明确拒绝 DEL、NUL、其他 C0、surrogate；平台在初次请求时 trim 后保存原正文，不修改模型意图。

### 1.4 统一响应、HTTP 和前端 Axios

```json
{"code":0,"message":"Success","data":{}}
```

业务失败均 HTTP200 + 非0 code、英文 message、data:null（422 参数、409 冲突、403 scope、404 不存在、410 原输入失效、503 临时不可用）。真实 HTTP400/401/413/415/429/500/502/503/504 为 transport，前端 axios error；HTTP200 code非0 warning 返回英文原文。POST preview 成功 raw image/png，否则 JSON envelope，必须按 MIME 分流。所有响应 no-store，禁止原始模型/私密路径/凭据返回浏览器。后端日志不打印完整 prompt、key、秘密或模型文件。
### 1.5 初始资源与超时预算

| 项 | 初始约束 |
|---|---|
| 浏览器/execute JSON | ≤1 MiB 请求；messages 最多 129 筆、content 字元總量 1..32000；生成 execute 的 prompt 1..32000 Unicode code points |
| Prompt Check | 用户通常等待 10–60 秒；后端整体异步期限 300 秒（包含 connect/read），Gateway route ≥360 秒，前端 text-create 单独 390 秒；回应≤64KiB，无 DB 连接或生成许可等待；独立有界 I/O 配额 |
| execute ACK/callback/receipt JSON | ≤64 KiB；execute 整体 40s，connect 5s，grant 窗口45s；不是生成耗时 |
| 模型 | 新任务 32 MiB URDF ZIP，旧受理 GLB 兼容；ZIP解压/文件数/路径依赖/三角面限制按实际平台 Render 验收 |
| 视图 | 每張 ≤8 MiB、單幀靜態 PNG，合法色彩模式及寬高均可，512×360 僅建議輸出；安全解碼沿用 Gallery 既有每軸 ≤8192、總像素 ≤16,777,216，CRC／IEND／完整解碼檢查；禁止 APNG、外部模型資料。 六正交＋等角七張；不同 key 必須，內容可因對稱相同。 |
| Text 并发 | text.maxActive 依据 API key 的实测并行生成能力，初值2仅联调建议；不以 Pod/worker 复制数推导 |
| 分发 | 按 global/text 活跃名额、admission_open、cooldown 与 due_at 判断；无独立滚动频率窗口 |
| 异常对账 | 默认1800s（delivering 可收紧截止）查精确 receiptKey；固定 +60s 最终检查，仍无有效终态则平台 failed/release |

### 1.6 部署资源与发布门槛
API-key 限额和租户/API 调度由 Text2CAD Service 实现并负责。Workshop 的配置限制正在执行的 Text job 总量，不强制同一 Text Pod 只能生成一笔，也不要求 Worker 和 Pod 一一对应。一个 Text job 可能触发多个 LLM HTTP/Tool 请求，不能把 Workshop job 并发数当成 API-key 实际 RPM/TPM；同事需在 provider 内实现 key 并发、速率、退避及预算，提交实测能力和上游 429/超时处理证据。多个 Pod 共用同一 API key 时须使用 provider 已有共享额度控制，或严格划分互斥 key/预算以确保全域 RPM/TPM；不允许每 Pod 独立假设享有全部额度。此为 provider 职责，不要求 Workshop 新建表。Workshop 不共享/存储 API 密钥。所有用户任务不是无限制系统命令；生成脚本在隔离低权限沙箱执行，禁止网络/主机访问，限制 CPU、内存、磁盘和超时；模型与 ZIP 进行实际结构检查。禁止在模型文件内保留外部资源地址、路径逃逸或生成脚本。未完成同事端正式多副本联测和权限边界前不開放正式部署。

### 1.7 坐标及实际模型验收
与 Image2CAD V2.4 一致：GLB Y-up 世界 +X右 +Y上 +Z前。URDF ROS Z-up 到 GLB 世界 (x,y,z)→(x,z,-y) 一次变换。六正交 front +Z/back -Z/left -X/right +X/top +Y/bottom -Y，top/bottom up -Z；iso 正交相机沿正 (+X,+Y,+Z)，同中心/尺寸边界/padding。URDF ZIP 默认姿态按合法中性姿态及 mimic 关系求正向运动学，七图必须对应同一默认姿势与真实模型，而非六图复制或 LLM 生成示意图。双方使用实际不对称手臂/夹爪验证视角、尺寸和关节；服务端不提供假几何。

## 2. 完整状态与时序
### 2.1 端到端时序
```mermaid
sequenceDiagram
    participant F as Browser
    participant P as Workshop API
    participant DB as PostgreSQL
    participant W as Text Worker
    participant S as Text2CAD Service
    participant L as LLM/API key pool
    participant M as MinIO
    loop Multi-round question and confirmation
        F->>P: POST job/text-create (conversationId, requestId, name, messages, locale)
        P->>DB: Check identity and team access
        P->>S: POST generation/prompt-check (requestId, messages, locale)
        S-->>P: stage, passed, feedback
        P->>DB: Recheck access
        P-->>F: Verdict only, no PG conversation and no Job
    end
    Note over F: Only after confirm + Y + passed: send final prompt
    F->>P: POST job/text-create (new requestId, name, prompt, options)
    P->>DB: Atomic name and requestId check, create Job and attempt
    P-->>F: JobResult queued
    W->>DB: Reserve global and text permit / dispatchId
    W->>S: POST generation/execute (immutable input and keys)
    S->>P: Callback claim (requestId, dispatchId, executionId, digest)
    P->>DB: Atomic grant, 1800s deadline
    P-->>S: Granted
    S-->>W: Accepted
    S->>L: Async generation, provider controls real capacity
    L-->>S: Result
    S->>P: Optional delivering, actual compute stopped
    P->>DB: Release once, delivery deadline bounded to 120s
    S->>M: Write immutable 8 outputs and terminal receipt
    S->>P: Terminal callback
    P->>DB: Durable terminal, release once
    Note over W,DB: If missing, check exact receipt at deadline and +60s
    Note over W,DB: Still invalid - failed and release logical permit only
    W->>M: Verify assigned outputs
    W->>DB: Pending review only if verified
    F->>P: List, preview 7 views, save or discard
```
模型服务可在 claim 前返回明确 busy（例如 API key 已达预算或暂不可用）。claim 被拒绝则绝不开始计算。Worker 收到 ACK 后释放短 HTTP 请求，但 PG Text permit 保持到真实停止或平台固定兜底截止；不能因 accepted 即释放 API-key 对应的生成容量。

### 2.2 状态与并发
```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> dispatching: atomic reserve dispatchId
    dispatching --> dispatching: ACK unknown, wait grant deadline
    dispatching --> queued: retryable BUSY or ungranted revoke, 30/60/90s
    dispatching --> failed: retry exhausted or permanent rejection
    dispatching --> running: first grant CAS
    running --> running: delivering releases logical permit
    running --> verifying: terminal succeeded
    running --> failed: terminal failed or platform cutoff
    verifying --> succeeded: all 8 verified, asset pending_review
    verifying --> failed: invalid delivery or verification timeout
    succeeded --> [*]
    failed --> [*]
```
SQL attempt states are queued/dispatching/running/verifying/succeeded/failed; delivering is a callback_receipt event; user phase remains running through verification. active = admitted_at present and released_at NULL. Effective new Text headroom = min(global cap - global active, text cap - Text active), max(0,...), gated by admission_open and cooldown. A Text job can use several LLM calls; provider owns its API-key scheduler. No per-Text-Pod "one" check, no worker per-task lifetime connection, no binding a job to a specific HTTP replica. Worker limits are I/O executor throughput safeguards only; Text business permits do not stay assigned to an arbitrary Worker process as capacity policy. Actual PG admission/release remains atomic independent of how many Worker replicas.
### 2.3 业务 phase 与审核
新建 Text 无上传阶段（公共 list 仍可查询其它来源）。队列 queued；预占/生成/交付/核验 running；核验成功 pending_review；用户决定 saved/discarded；确定失败 failed。前端只按 Job API 查询 PG，在活跃任务时轮询；不打 provider 状态接口，不扫 MinIO。保存/废弃与计算并发无关。用户重试只在权威终态允许，旧 attempt 不可写新资产键。源任务 input_payload 已在 PG，不重复上传；不得将 prompt 当成 MinIO key。
### 2.4 存储协议
Text 无媒体输入对象；PG input_payload 为 `{prompt,options}`，实际输出路径由平台明确分配，私有 bucket 下采用现有队伍唯一 ID namespace。modelKey 后缀 GLB 为 model.glb，URDF 为 robot.zip，7 个 views.*.png 与 attempt 专属 receiptKey 一共9个互不相同的 key。所有结果写入前验证权限、身份和当前执行上下文。条件创建 If-None-Match:*；同键已有必须 hash/bytes/MIME 完全相同，禁止覆盖冲突；模型服务无 Delete/List/非 AI 路径权限（部署支持时）。先写完整八文件，再写 ≤64 KiB 最终 receipt.json（等于终态 callback 无 envelope），随后 callback。失败时必须确认 computation 和 future writes 全部停止；若 MinIO 挂掉可直接发送权威 failed；两处都挂保留 permit，异常告警。平台只访问给定键，不自报 URL 或路径；校验真实字节/格式/解码/可引用资源，成功才显示。失败/废弃清理仅已确定停止、无引用且过安全期的分配对象，receipt独立保留≥30天。用户编辑保存仍按同 logical assetId 原子替换整套 manifest，不建立用户可见历史版本。

URDF ZIP：一個可確定的主 URDF 與完整引用依賴，保存原始 ZIP 完整 bytes/hash；允許未引用的安全附件（README、JSON、設定、其他原始資料等），不執行、不遞迴解包附件、不向普通瀏覽器公開。引用 mesh 依 Render 真實能力（STL、GLB、DAE、OBJ、PLY 等）；Workbench Verify 只驗有界檔案與引用，未新增原生 Render 依賴；實際 codec／幾何運算在 Render 編輯入口檢查，不重新繪製七張 Provider 預覽。拒絕真正不合法或無法安全解析的結構、路徑穿越、重複/歧義依賴、symlink、加密、解壓炸彈、外部 URI/network 及不受支援的執行式格式；ZIP 必須為標準 ZIP、不可偽裝原始 XML、不得默默改寫已驗證 hash 的物件。既有 32 MiB 模型／256 entries／64 MiB 解包／2 MiB XML 等資源邊界依共同 Render validator；GLB 2.0 Verify 檢查容器、可靜態驗證的引用/連接、必要外部資源與安全邊界，保留合法常見擴展及 opaque extras/chunks；Render 原生 codec/材質/幾何在實際使用時檢查。尚未支援的 required extension 可能在編輯時得到清楚能力錯誤。生成成功不代表所有編輯能力可用。多個主 URDF 仍須確定入口，不隨意猜測。

## 3. Text2CAD Service：2 个接口

| ID | Method & Path | 功能 | 调用者 |
|---|---|---|---|
| 3.2.1 | POST /api/text2cad/v1/generation/execute | 快速分发一次固定 URDF 生成（历史 GLB 兼容） | Text Worker |
| 3.2.2 | POST /api/text2cad/v1/generation/prompt-check | 生成前描述品质检查 | Workshop Backend |

### 3.2.1 · POST `/api/text2cad/v1/generation/execute` · 快速分发文本模型生成

**通道 B | application/json | 私網 Text2CAD Service | X-API-Key: <WORKSHOP_INTERNAL_API_KEY>**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| requestId | UUIDv4 | 是 | 执行 attempt 的稳定 ID，不是浏览器 ID |
| dispatchId | UUIDv4 | 是 | 此次预占 epoch，未授权撤销再分发更新 |
| sourceType | const text | 是 | 不可变实际业务来源 |
| input | TextInput | 是 | 已规范的 prompt、options |
| output | Output | 是 | bucket、modelKey、7 views、receiptKey，完整键均不同 |

**请求示例（URDF）**
```json
{
  "requestId": "3f837f9a-de59-460d-a899-f66be787b366",
  "sourceType": "text",
  "input": {
    "prompt": "設計一個晶圓搬運用雙指平行夾爪，開合行程 30 mm。",
    "options": {
      "format": "urdf"
    }
  },
  "output": {
    "bucket": "workshop-private",
    "modelKey": "robotic_workshop/3d_workbench/T001/2026/12/23/assets/A001/robot.zip",
    "views": {
      "front": "robotic_workshop/3d_workbench/T001/2026/12/23/assets/A001/previews/front.png",
      "back": "robotic_workshop/3d_workbench/T001/2026/12/23/assets/A001/previews/back.png",
      "left": "robotic_workshop/3d_workbench/T001/2026/12/23/assets/A001/previews/left.png",
      "right": "robotic_workshop/3d_workbench/T001/2026/12/23/assets/A001/previews/right.png",
      "top": "robotic_workshop/3d_workbench/T001/2026/12/23/assets/A001/previews/top.png",
      "bottom": "robotic_workshop/3d_workbench/T001/2026/12/23/assets/A001/previews/bottom.png",
      "iso": "robotic_workshop/3d_workbench/T001/2026/12/23/assets/A001/previews/iso.png"
    },
    "receiptKey": "robotic_workshop/3d_workbench/T001/2026/12/23/jobs/J001/attempts/3f837f9a-de59-460d-a899-f66be787b366/receipt.json"
  },
  "dispatchId": "b721c2f1-c3aa-45ad-9f03-557f76c1f031"
}
```

**成功 data：ExecuteResult**

| 字段 | 类型 | 必填 | 约束 |
|---|---|---|---|
| requestId | UUIDv4 | 是 | 与请求一致 |
| dispatchId | UUIDv4 | 是 | 与请求一致 |
| state | accepted / busy | 是 | accepted 仅在平台原子 grant 后；busy 明确未 claim、未开始 |
| executionId | UUIDv4 | accepted | 原本地实例 ID |
| retryAfterSeconds | integer | busy | 1..60 秒，仅建议最短退避 |

**accepted**

```json
{
  "code": 0,
  "message": "Success",
  "data": {
    "requestId": "3f837f9a-de59-460d-a899-f66be787b366",
    "dispatchId": "b721c2f1-c3aa-45ad-9f03-557f76c1f031",
    "executionId": "4da7f7fa-a8aa-4efc-9bd5-491b4e96cd30",
    "state": "accepted"
  }
}
```

**busy**

```json
{
  "code": 0,
  "message": "Success",
  "data": {
    "requestId": "3f837f9a-de59-460d-a899-f66be787b366",
    "dispatchId": "b721c2f1-c3aa-45ad-9f03-557f76c1f031",
    "state": "busy",
    "retryAfterSeconds": 5
  }
}
```

**failure**

```json
{
  "code": 409,
  "message": "Dispatch is not granted.",
  "data": null
}
```

**业务执行规则。** Text Worker 先在 PG 预占 global、text permit 后才发短 HTTP；provider 不必有本地一任务限制，只需确认已接收、真实能以受控 API key 执行。provider 创建一次性 executionId，按请求计算摘要，然后调用 D claim；只在明确得到 grant 后启动一次生成。先收到 claim 后收到 execute ACK、ACK 丢失或重复请求均不能重启计算。如果未取得 grant 不得执行，即使本地仍有 payload。明确 preclaim BUSY、授予窗口超时且 PG 证明未授权才能退回队列，保留同 requestId/输入/输出，下一次换 dispatchId；其它情况永远不能只凭短超时或 429 释放已授权 permit。短 ACK 非最终结果，也不等所有 LLM 请求完成。真实长期任务由 D callback 更新。

### 3.2.2 · POST `/api/text2cad/v1/generation/prompt-check` · 多輪需求引導

**通道 B2 | application/json | 私網 Text2CAD Service | X-API-Key: <WORKSHOP_INTERNAL_API_KEY>，不接觸瀏覽器。**

#### 3.2.2.1 接口

| 項目 | 規格 |
|---|---|
| Method | POST |
| Path | `/api/text2cad/v1/generation/prompt-check` |
| Content-Type | application/json（UTF-8） |
| 呼叫方 | Workshop Backend → Text2CAD Service |
| 執行方式 | 同步回傳當輪結果；上游無狀態，不建立 Job、不啟動 CAD 生成 |
| Timeout | 平台預設 300 秒，依環境變數調整 |

前端維護完整對話，每輪將歷史送至 Workshop Backend，再由後端傳給 PromptCheck。上游不保留 Session、不需連 PG；每輪由 Workshop API 注入 X-API-Key，不接收瀏覽器登入 Token。

#### 3.2.2.2 Request

| 欄位 | 型別 | 必填 | 說明 |
|---|---|---|---|
| requestId | string (UUIDv4) | Y | 每輪唯一；同輪重試沿用原 ID |
| messages | array | Y | 完整問答歷史，依時間順序排序 |
| messages[].role | string | Y | `user` 或 `assistant` |
| messages[].content | string | Y | 原始文字或 Markdown |
| locale | string | N | 指定回覆語系，預設 `zh-TW` |

- 首輪為一筆 user 訊息；之後交替追加 assistant 與 user 訊息，每次請求最後一筆為 user。
- assistant 的 content 保存上一輪完整 feedback（含選項語法）；user 保存選擇或輸入的原文。
- messages 使用原生 JSON 陣列，不轉成 JSON 字串，不另傳 prompt、sessionId。
- requestId 僅作為識別與重試追蹤，不作為 Session 或授權依據。

##### 首輪請求範例

```json
{
  "requestId": "45ba51f1-64f8-4c7d-a7db-ff5a271b2061",
  "locale": "zh-TW",
  "messages": [
    {
      "role": "user",
      "content": "設計一個晶圓搬運夾爪，安裝在機械手臂末端。"
    }
  ]
}
```

##### 後續請求範例

```json
{
  "requestId": "9a84a457-0a10-423e-b44e-e466dff4f1a4",
  "locale": "zh-TW",
  "messages": [
    {"role": "user", "content": "設計一個晶圓搬運夾爪，安裝在機械手臂末端。"},
    {"role": "assistant", "content": "### 請問您要搬運哪種尺寸的晶圓？\n\n晶圓尺寸將影響夾爪的整體開口。\n\n```single\nA. 12 吋（300 mm）\nB. 8 吋（200 mm）\nC. 6 吋（150 mm）\n```\n\n若有其他尺寸，也可以直接輸入。"},
    {"role": "user", "content": "A. 12 吋（300 mm）"}
  ]
}
```

#### 3.2.2.3 Response

遵循既有 HTTP / code / message / data 結構。

| 欄位 | 型別 | 必填 | 說明 |
|---|---|---|---|
| code | integer | Y | 0 表示成功 |
| message | string | Y | Success 或英文錯誤訊息 |
| data.stage | string | Y | question / confirm / passed |
| data.passed | boolean | Y | 是否最終通過 |
| data.feedback | string | Y | 完整 Markdown，通過時為空字串 |

| stage | passed | feedback | 說明 |
|---|---|---|---|
| question | false | 非空 Markdown | 提出問題、選項、說明或請使用者補充 |
| confirm | false | 非空 Markdown | 完整且可獨立用於生成的建模 Prompt，等待確認 |
| passed | true | "" | 已確認且最終檢查通過 |

上述組合為唯一合法狀態。

#### 3.2.2.4 Feedback Markdown 範例

##### 4.1 單選（question）

以下整段即為 feedback，標題、說明、選項與補充文字皆屬同一段 Markdown。

````markdown
##### 請問您要搬運哪種尺寸的晶圓？

晶圓尺寸將影響夾爪的整體開口。

```single
A. 12 吋（300 mm）
B. 8 吋（200 mm）
C. 6 吋（150 mm）
```

若有其他尺寸，也可以直接輸入。
````

完整 HTTP 200 Response：

```json
{
  "code": 0,
  "message": "Success",
  "data": {
    "stage": "question",
    "passed": false,
    "feedback": "### 請問您要搬運哪種尺寸的晶圓？\n\n晶圓尺寸將影響夾爪的整體開口。\n\n```single\nA. 12 吋（300 mm）\nB. 8 吋（200 mm）\nC. 6 吋（150 mm）\n```\n\n若有其他尺寸，也可以直接輸入。"
  }
}
```

前端顯示單選元件及底部自由輸入框。選擇 A 時回傳單筆 user 訊息：`A. 12 吋（300 mm）`，也可自由補充。

##### 4.2 多選（question）

````markdown
##### 您有哪些夾持設計需求？

可複選符合實際搬運條件的項目。

```multi
A. 避免碰觸晶圓表面
B. 柔性接觸面
C. 可調整夾持開口
```

有其他需求也可以補充。
````

完整 HTTP 200 Response：

```json
{
  "code": 0,
  "message": "Success",
  "data": {
    "stage": "question",
    "passed": false,
    "feedback": "### 您有哪些夾持設計需求？\n\n可複選符合實際搬運條件的項目。\n\n```multi\nA. 避免碰觸晶圓表面\nB. 柔性接觸面\nC. 可調整夾持開口\n```\n\n有其他需求也可以補充。"
  }
}
```

使用者選 A、B 並補充「採用邊緣夾持」時，前端合併成一條 user 訊息：

```text
A. 避免碰觸晶圓表面
B. 柔性接觸面
採用邊緣夾持
```

##### 4.3 自由回答（question）

```markdown
##### 請補充末端安裝介面

若已知，可提供：
- 法蘭直徑與孔距
- 接口方向與可用空間

若尚未確定，也可直接說明。
```

沒有 single 或 multi 區塊，則全部按普通 Markdown 呈現，只使用底部輸入框。

##### 4.4 最終規格（confirm）

```markdown
## 建模規格

- 類型：晶圓搬運夾爪
- 搬運物件：300 mm 晶圓
- 夾持方式：邊緣夾持、柔性接觸面
- 不得碰觸晶圓表面
- 安裝介面：標準末端法蘭，孔位未定
- 輸出格式：URDF，可供後續關節調整及組裝
```

```json
{
  "code": 0,
  "message": "Success",
  "data": {
    "stage": "confirm",
    "passed": false,
    "feedback": "## 建模規格\n\n- 類型：晶圓搬運夾爪\n- 搬運物件：300 mm 晶圓\n- 夾持方式：邊緣夾持、柔性接觸面\n- 不得碰觸晶圓表面\n- 安裝介面：標準末端法蘭，孔位未定\n- 輸出格式：URDF，可供後續關節調整及組裝"
  }
}
```

前端依 stage 顯示「確認生成（Y）／需要調整（N）」。無須由 AI 生成按鈕或 confirm 標記。feedback 僅包含完整建模規格，不附加 y/n 操作提示，不得將未知尺寸擅自寫為已確認。

##### 4.5 最終通過（passed）

使用者確認最近一次規格後，前端追加 user 訊息 `y`。Text2CAD 確認符合要求後：

```json
{
  "code": 0,
  "message": "Success",
  "data": {
    "stage": "passed",
    "passed": true,
    "feedback": ""
  }
}
```

前端只將上一輪已明確確認的完整規格送入正式生成接口（`prompt: string`），後端將持久化的 final prompt 投影至 Worker。不得將 y 或整段歷史送入生成。

使用者點「需要調整（N）」才展開輸入框。填寫後合併成一條 user 訊息，例如 `n\n請增加防滑墊`，再附帶完整歷史送出。Text2CAD 繼續 question 或重新 confirm。

#### 3.2.2.5 Markdown 轉換規則

- 只定義兩種自訂 fenced code block：`single`、`multi`；其餘均為標準 Markdown。
- 每個問答回覆最多一個選項區塊。可出現在說明的任意位置，區塊前後文字保留原順序。
- 選項一行一項，採 A.、B.、C. 等大寫英文字母連續編號。選項不得重複、留空或包含多行。
- 前端依區塊類型渲染單選/多選，回傳帶編號的完整文字；自由文字亦可輸入。選擇與補充合成一筆 user 訊息。
- 普通 Markdown 項目、表格、程式碼不轉成選項；語法不符合時降級為普通內容，仍可自由回覆。
- 不執行 Markdown 內的 HTML、腳本或不安全連結；採安全渲染。

#### 3.2.2.6 狀態機

```mermaid
stateDiagram-v2
    [*] --> question
    question --> question: 資訊不足
    question --> confirm: 規格完整
    confirm --> question: N + 補充，仍需追問
    confirm --> confirm: N + 補充，重新整理
    confirm --> passed: Y 且最終檢查通過
    passed --> [*]
```

即便首輪描述已足夠完整，也可直接回到 confirm，不可跳過使用者確認。收到 y 前不得回傳 passed；需求變更後必須重新確認。

#### 3.2.2.7 Locale（18 種）

Request 指定語系後，feedback 的問題、選項、敘述、最終建模規格均以該語系輸出。固定協議值（role、stage、single、multi、A/B/C、y/n）不翻譯，錯誤 message 使用英文。

| locale | 語系 |
|---|---|
| zh-TW | 繁體中文（臺灣，預設） |
| en-US | 英文（美國） |
| ja-JP | 日文 |
| ko-KR | 韓文 |
| vi-VN | 越南文 |
| th-TH | 泰文 |
| id-ID | 印尼文 |
| hi-IN | 印地文 |
| ar-SA | 阿拉伯文 |
| fr-FR | 法文 |
| de-DE | 德文 |
| es-ES | 西班牙文 |
| pt-BR | 葡萄牙文（巴西） |
| it-IT | 義大利文 |
| nl-NL | 荷蘭文 |
| pl-PL | 波蘭文 |
| tr-TR | 土耳其文 |
| ru-RU | 俄文 |

#### 3.2.2.8 邊界與錯誤處理

- 保留 V2.4 原有請求 JSON ≤1 MiB、回應 JSON ≤64 KiB。多輪 messages 最多 129 筆（最多 64 assistant／65 user），content Unicode 字元總量上限 32,000；超過時明確提示，不靜默截斷。最終 Prompt 亦應符合生成服務既有 32,000 字元限制。
- 嚴格 JSON，拒絕重複鍵、未知欄位、非法 Unicode；JSON 語法錯誤 HTTP 400，合法 JSON 但欄位無效依既有 HTTP 200/code 422。
- 正常多輪追問及確認為 HTTP 200/code=0；上游錯誤、逾時、忙碌或格式異常按既有規範處理，不能返回假通過。上游無可用結果時平台返回相應 503/504。
- 產品引導由前端控制：最近一次 confirm 明確回覆 y 且上游 passed 才送出獨立生成請求。後端不保存對話或重驗歷史前綴；PromptCheck 不作安全授權。
- PromptCheck 不占用 CAD 生成配額，不持有長時間 PG transaction，不啟動 CAD Worker；生成服務接口和回呼保持既有契約。

## 4. Workshop Backend：7 个接口（6 公共任务 + 1 内部 Callback）

| ID | POST 路径 | 通道 | 作用 |
|---|---|---|---|
| 4.2.1 | /api/workbench/v1/job/text-create | C | 多輪需求引導，最終確認且通過才建 Job |
| 4.2.2 | /api/workbench/v1/job/list | C | 公共分页/筛选/统计 |
| 4.2.3 | /api/workbench/v1/job/detail | C | 公共详情 |
| 4.2.4 | /api/workbench/v1/job/retry | C | 原任务安全重试 |
| 4.2.5 | /api/workbench/v1/job/preview | C | 指定预览 |
| 4.2.6 | /api/workbench/v1/job/decide | C | 储存/废弃 |
| 4.2.7 | /api/workbench/v1/internal/job-callback | D | 共享启动授权、执行状态和终态 |

### 4.2.1 · POST `/api/workbench/v1/job/text-create` · 多輪建模需求確認與建立任務

**通道 C | application/json | Authorization: Bearer**

| 欄位 | 型別 | 必填 | 說明 |
|---|---|---|---|
| conversationId | UUIDv4 | 是 | 前端每次新對話產生，所有輪次沿用；不得跨工作區、使用者或模型名稱復用 |
| requestId | UUIDv4 | 是 | 每輪唯一；同輪不確定回應或重試必須保留原 ID 與完全相同的輸入 |
| name | string | 是 | 1..128、trim/NFC，禁止路徑分隔符、控制字元、SINGLE-/ASSEMBLY- 前綴；新任務固定 URDF ZIP |
| messages | array | 是 | 完整原生 JSON 歷史，格式與 B2 完全一致；第一筆／最後一筆為 user，中間交替 assistant、user |
| locale | string | 否 | 18 語系之一，預設 zh-TW；單一對話內保持一致 |

**首輪請求：**
```json
{
  "conversationId": "6db97bd5-4cfb-43c9-b77e-56dc53b009f2",
  "requestId": "45ba51f1-64f8-4c7d-a7db-ff5a271b2061",
  "name": "晶圓搬運夾爪",
  "locale": "zh-TW",
  "messages": [
    {
      "role": "user",
      "content": "設計一個晶圓搬運夾爪，安裝於機械手臂末端。"
    }
  ]
}
```

**問答階段：** 正常 HTTP 200 / code0，不建立 Job。
```json
{
  "code": 0,
  "message": "Success",
  "data": {
    "stage": "question",
    "passed": false,
    "feedback": "### 請問您要搬運哪種尺寸的晶圓？\n\n晶圓尺寸將影響夾爪的整體開口。\n\n```single\nA. 12 吋（300 mm）\nB. 8 吋（200 mm）\nC. 6 吋（150 mm）\n```\n\n若有其他尺寸，也可以直接輸入。"
  }
}
```

下一輪追加上一輪完整 feedback 及使用者回答，換新 requestId，conversationId/name/locale 不變。
```json
{
  "conversationId": "6db97bd5-4cfb-43c9-b77e-56dc53b009f2",
  "requestId": "9a84a457-0a10-423e-b44e-e466dff4f1a4",
  "name": "晶圓搬運夾爪",
  "locale": "zh-TW",
  "messages": [
    {
      "role": "user",
      "content": "設計一個晶圓搬運夾爪，安裝於機械手臂末端。"
    },
    {
      "role": "assistant",
      "content": "### 請問您要搬運哪種尺寸的晶圓？\n\n晶圓尺寸將影響夾爪的整體開口。\n\n```single\nA. 12 吋（300 mm）\nB. 8 吋（200 mm）\nC. 6 吋（150 mm）\n```\n\n若有其他尺寸，也可以直接輸入。"
    },
    {
      "role": "user",
      "content": "A. 12 吋（300 mm）"
    }
  ]
}
```

**規格確認階段：** 不建立 Job，回傳完整可生成的規格。
```json
{
  "code": 0,
  "message": "Success",
  "data": {
    "stage": "confirm",
    "passed": false,
    "feedback": "## 建模規格\n\n- 搬運 300 mm 晶圓\n- 邊緣夾持、柔性接觸面\n- 輸出 URDF"
  }
}
```

使用者點「確認生成（Y）」時追加 assistant 的完整 confirm feedback，再追加 user 的 `y`；需要調整（N）才展開補充輸入，追加 `n\n補充內容` 一筆消息並繼續問答。

**最終通過（仍未建立任務）：** B2 與公開問答接口均只返回 verdict，不返回 job。

```json
{"code":0,"message":"Success","data":{"stage":"passed","passed":true,"feedback":""}}
```

**正式建立任務（同一路徑、第二種 request schema）：** 前端取得合法 passed 後，以全新 requestId 將最後確認的完整 prompt 送出，禁止傳 y 或完整歷史。

```json
{
  "requestId":"8049b80e-61d2-46ae-83cf-76c2fd94eaf2",
  "name":"晶圓搬運夾爪",
  "prompt":"## 建模規格\n\n- 搬運 300 mm 晶圓\n- 邊緣夾持、柔性接觸面\n- 輸出 URDF",
  "options":{"format":"urdf"}
}
```

```json
{"code":0,"message":"Success","data":{"jobId":"15952105-1387-411f-b5df-e161acfce672","attemptNo":1,"phase":"queued"}}
```

**業務失敗：**

```json
{"code":422,"message":"Enter a valid generation prompt.","data":null}
```

**業務規則。** 瀏覽器記憶體保留完整歷史及每輪 requestId；同輪不確定重試沿用原 ID 和原 payload。後端每輪只驗證身份、隊伍、name、locale、messages 格式與長度，將 requestId/messages/locale 轉送無狀態 B2，回覆後重新驗證隊伍權限。問答不建立 Job、attempt、asset，不落 PG，不持有上游等待期間的 PG 交易或生成 permit；不存在對話表、持久問答收據或後端歷史前綴驗證。PromptCheck 是產品引導，不作安全授權。前端禁止在 non-confirm 階段接受 passed 並建立 Job。

正式請求是獨立的業務命令：後端權限、來源 admission、名稱與 requestId 去重在同一交易檢驗；同一 requestId／同一正式 payload 回原 Job receipt，不重複建立。名字衝突回 code409，允許改名後以新 ID 再送。正式頁面固定 URDF；底層 options.format 支援 urdf（預設）與 glb 相容路徑。Worker 從持久化 final prompt 和 options 生成，不保存對話或 y/n，不把 prompt 寫入路徑或日誌。

**前端交互。** 初始與引導階段的右側固定描述範例和提示，不顯示問答歷史；左側顯示 Markdown 問題、單選／多選與自由輸入，confirm 左側顯示最終規格。N 展開補充文字，Y 送出 y；合法 passed 後另送正式生成請求並收到真實 JobResult 才導向任務中心。等待小機器人動效，18 語系，前端預設 390s／Gateway ≥360s，模式不保存會話。

### 4.2.2 · POST `/api/workbench/v1/job/list` · 公共任务中心分页筛选与状态统计


**通道 C | application/json | 仅此通道要求 Authorization: Bearer token**

统一 image/video/text；sourceType=image_video 时同时筛选 image 与 video。查询只读 DB，按队伍、keyword、sourceType 做基础集，keyword 为字面 case-insensitive 子串（SQL 参数绑定，转义 %, _ 和反斜线，禁止用户 keyword 变成通配表达式），summary 忽略 phase；total 和 items 再应用 phase，均用同一个一致性快照。创建时间倒序、jobId 倒序稳定排序；空页保留 total 与 summary，8 个状态数均返回。示例为完整匹配页；total 与 summary.running 一致。


**请求字段**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `page` | integer | 是 | ≥1；≤1000000 |
| `pageSize` | 1..36 | 是 | 頁大小有界整數，UI 可保留 9/18/36 預設選項 |
| `keyword` | string | 条件/可选 | 按模型名不区分大小写的字面子串匹配；长度≥1；长度≤128 |
| `sourceType` | image / video / image_video / text | 条件/可选 | 筛选值 image_video 同时选择 image 和 video；返回来源仍为实际类型 |
| `phase` | uploading / upload_failed / queued / running / pending_review / failed / saved / discarded | 条件/可选 | 见业务规则 |

**请求示例**

```json
{
  "page": 1,
  "pageSize": 9,
  "keyword": "Gripper",
  "sourceType": "text",
  "phase": "running"
}
```

**成功 data：`Jobs`**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `total` | integer | 是 | ≥0；≤2147483647 |
| `summary` | PhaseSummary | 是 | 见业务规则 |
| `items` | JobSummary[] | 是 | 项数≥0；项数≤36 |

```json
{
  "code": 0,
  "message": "Success",
  "data": {
    "total": 2,
    "summary": {
      "uploading": 0,
      "upload_failed": 0,
      "queued": 3,
      "running": 2,
      "pending_review": 5,
      "failed": 1,
      "saved": 12,
      "discarded": 3
    },
    "items": [
      {
        "jobId": "J001",
        "name": "SINGLE-Wafer Gripper",
        "sourceType": "text",
        "phase": "running",
        "attemptNo": 1,
        "progress": 0.65,
        "createdBy": "NT001",
        "createdAt": "2026-12-23T01:20:00Z",
        "updatedAt": "2026-12-23T01:25:00Z",
        "canRetry": false,
        "availableViews": []
      },
      {
        "jobId": "J000",
        "name": "SINGLE-Robot Gripper",
        "sourceType": "text",
        "phase": "running",
        "attemptNo": 1,
        "progress": 0.65,
        "createdBy": "NT001",
        "createdAt": "2026-12-23T01:19:00Z",
        "updatedAt": "2026-12-23T01:25:00Z",
        "canRetry": false,
        "availableViews": []
      }
    ]
  }
}
```

**失败示例（HTTP 200）**

```json
{
  "code": 422,
  "message": "Unsupported page size.",
  "data": null
}
```


### 4.2.3 · POST `/api/workbench/v1/job/detail` · 公共任务详情


**通道 C | application/json | 仅此通道要求 Authorization: Bearer token**

读取最新执行与资产决定；不直接调用 AI、不启动任务。失败返回 code=0、phase=failed、errorCode/errorMessage；canRetry 由后台依当前权利、权威终态、输入有效且无活动 attempt 判断，列表与详情的提示来自同一 PG 状态和输入有效期快照，不对每行做外部 HEAD。真正 retry 时再次锁定验证输入存在/完整、上游终止和权限；Text 输入为已持久 PG prompt/options，不读取媒体对象或要求 inputExpiresAt。


**请求字段**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `jobId` | string | 是 | 不透明 ID，区分大小写；长度≥1；长度≤128 |

**请求示例**

```json
{
  "jobId": "J001"
}
```

**成功 data：`JobDetail`**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `jobId` | string | 是 | 不透明 ID，区分大小写；长度≥1；长度≤128 |
| `attemptNo` | integer | 是 | ≥0；≤2147483647 |
| `phase` | uploading / upload_failed / queued / running / pending_review / failed / saved / discarded | 是 | 见业务规则 |
| `progress` | number | 条件/可选 | 仅真实可知的进度；未知省略；≥0；≤1 |
| `errorCode` | string | 条件/可选 | 稳定英文机器错误码；长度≥1；长度≤64 |
| `name` | string | 是 | 模型显示名称，系统加 SINGLE- 前缀（生成单体）；长度≥8；长度≤135 |
| `sourceType` | image / video / text | 是 | 公共任务实际来源；文字创建见本文件4.2.1 |
| `createdBy` | string | 是 | 不透明 ID，区分大小写；长度≥1；长度≤128 |
| `createdAt` | string (date-time) | 是 | UTC RFC 3339，Z 结尾 |
| `updatedAt` | string (date-time) | 是 | UTC RFC 3339，Z 结尾 |
| `canRetry` | boolean | 是 | 后端给出的当前可重试操作权限与条件 |
| `errorMessage` | string | 条件/可选 | 面向用户的简洁英文文案，无堆栈、凭证；长度≥1；长度≤512 |
| `inputExpiresAt` | string (date-time) | 条件/可选 | UTC RFC 3339，Z 结尾 |
| `availableViews` | View[] | 是 | 当前授权且已验证的可读视角；非 pending_review/saved 一律为空；saved 后资产软删除也为空；可读历史资产固定六项，新 V2.4 image/video/text 固定七项（front/back/left/right/top/bottom/iso），不能返回部分视角。JobSummary 与 JobDetail 均必填，列表仅使用 PG 中已核验的 manifest，不对每行访问 MinIO |

```json
{
  "code": 0,
  "message": "Success",
  "data": {
    "jobId": "J001",
    "name": "SINGLE-Wafer Gripper",
    "sourceType": "text",
    "phase": "failed",
    "attemptNo": 2,
    "createdBy": "NT001",
    "createdAt": "2026-12-23T01:20:00Z",
    "updatedAt": "2026-12-23T01:25:00Z",
    "canRetry": true,
    "availableViews": [],
    "errorCode": "GENERATION_TIMEOUT",
    "errorMessage": "Model generation timed out."
  }
}
```

**失败示例（HTTP 200）**

```json
{
  "code": 404,
  "message": "Job not found.",
  "data": null
}
```


### 4.2.4 · POST `/api/workbench/v1/job/retry` · 原任务安全重试


**通道 C | application/json | 仅此通道要求 Authorization: Bearer token**

只允许 canRetry 且 attemptNo 匹配的 confirmed failed，锁 job + active attempt，返回同 jobId、新 attemptNo 及新输出 asset/key；重复同 requestId 返回持久化的原执行号和原 acceptance（即使其后已开启更新的 attempt）；前端若收到小于已见 attemptNo 的响应必须忽略旧状态并刷新详情。上游未终止或 unknown 不自动开放重试。交付失败优先让 provider 在 delivering 内补交，不重新占用 GPU；终态后若不能安全复用，只能按显式重试策略新 attempt。


**请求字段**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `jobId` | string | 是 | 不透明 ID，区分大小写；长度≥1；长度≤128 |
| `requestId` | string (uuid) | 是 | 调用方幂等 UUIDv4；重发同一操作保持不变 |
| `expectedAttemptNo` | integer | 是 | ≥1；≤2147483647 |

**请求示例**

```json
{
  "jobId": "J001",
  "requestId": "e1d63076-5221-435e-8d44-883340712345",
  "expectedAttemptNo": 1
}
```

**成功 data：`JobResult`**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `jobId` | string | 是 | 不透明 ID，区分大小写；长度≥1；长度≤128 |
| `attemptNo` | integer | 是 | ≥0；≤2147483647 |
| `phase` | uploading / upload_failed / queued / running / pending_review / failed / saved / discarded | 是 | 见业务规则 |
| `progress` | number | 条件/可选 | 仅真实可知的进度；未知省略；≥0；≤1 |
| `errorCode` | string | 条件/可选 | 稳定英文机器错误码；长度≥1；长度≤64 |

```json
{
  "code": 0,
  "message": "Success",
  "data": {
    "jobId": "J001",
    "attemptNo": 2,
    "phase": "queued"
  }
}
```

**失败示例（HTTP 200）**

```json
{
  "code": 410,
  "message": "Generation input expired.",
  "data": null
}
```


### 4.2.5 · POST `/api/workbench/v1/job/preview` · 读取指定执行版本的单张预览


**通道 C | application/json | 仅此通道要求 Authorization: Bearer token**

仅当前 attempt、已验完整的 pending_review/saved、未软删除资产，由同队或授权管理员读取；读取开始时固定当前 PG manifest＋资产 revision 与 attempt，私有桶读取完成后，再次核对授权、同 revision/manifest、状态和未软删除，任一变化拒绝（HTTP 200 code=409 或不可见 404），前端刷新并重新请求。不得从旧 manifest 返回已替换字节。新 V2.4 image/video/text attempt 必须七视角齐全；V2.3 历史仅六视角的资产不伪造 iso，读取不存在的 iso 返回 code404 / Preview view not available.。读取授权线性化点为最终核验；不能承诺撤销已发出的 bytes。成功 HTTP200 image/png，不暴露 model key；失败 HTTP200 JSON 业务错误。浏览器 POST Blob，Content-Type 分流，及时 revoke。


**请求字段**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `jobId` | string | 是 | 不透明 ID，区分大小写；长度≥1；长度≤128 |
| `attemptNo` | integer | 是 | ≥1；≤2147483647 |
| `view` | front / back / left / right / top / bottom / iso | 是 | 六个正交视角 + 一个等角视角 |

**请求示例**

```json
{
  "jobId": "J001",
  "attemptNo": 2,
  "view": "iso"
}
```

**成功返回**：HTTP 200，Content-Type: image/png，Cache-Control: private, no-store，Body 为完整 PNG（无 JSON 包装）。

**失败示例（HTTP 200）**

```json
{
  "code": 409,
  "message": "Preview not ready or attempt changed.",
  "data": null
}
```


### 4.2.6 · POST `/api/workbench/v1/job/decide` · 保存或废弃指定执行


**通道 C | application/json | 仅此通道要求 Authorization: Bearer token**

仅当前 pending_review；同一事务锁 job/asset，持久记录决定的 actor、requestId、规范化摘要和稳定响应；save 可传名称后缀，省略沿用任务名；系统统一 SINGLE-，不搬文件不造版本。discard 禁止 name，仅标记不可见。不允许并发 save/discard 双赢；同 requestId+同 payload 重放原决定快照（assetId、state、当时决定的名称），即使后续资产改名或软删；只有原决定的同 actor、同 workspace、同 requestId 且同 payload 可重放快照。决定已完成后不同 requestId 一律业务409（包括相同动作），UI 刷新；同 requestId 但 actor/范围/动作/名称不一致不能冒用原响应。跨资产相同作用域的决定键也禁止复用。


**请求字段**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `jobId` | string | 是 | 不透明 ID，区分大小写；长度≥1；长度≤128 |
| `attemptNo` | integer | 是 | ≥1；≤2147483647 |
| `requestId` | string (uuid) | 是 | 调用方幂等 UUIDv4；重发同一操作保持不变 |
| `action` | save / discard | 是 | 见业务规则 |
| `name` | string | 条件/可选 | 模型名称后缀，去除首尾空白；不要带系统前缀；显示名允许常见标点，禁止控制字元，匯出另安全處理；长度≥1；长度≤128 |

**请求示例**

```json
{
  "jobId": "J001",
  "attemptNo": 2,
  "requestId": "e1d63076-5221-435e-8d44-883340712345",
  "action": "save",
  "name": "Wafer Gripper"
}
```

**成功 data：`AssetDecision`**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `assetId` | string | 是 | 不透明 ID，区分大小写；长度≥1；长度≤128 |
| `state` | saved / discarded | 是 | 见业务规则 |
| `name` | string | 是 | 模型显示名称，系统加 SINGLE- 前缀（生成单体）；长度≥8；长度≤135 |

```json
{
  "code": 0,
  "message": "Success",
  "data": {
    "assetId": "A001",
    "state": "saved",
    "name": "SINGLE-Wafer Gripper"
  }
}
```

**失败示例（HTTP 200）**

```json
{
  "code": 409,
  "message": "Asset already decided.",
  "data": null
}
```


### 4.2.7 · POST `/api/workbench/v1/internal/job-callback` · 公共内部启动授权及执行结果回调

**通道 D | application/json | Text2CAD → Workshop API；X-API-Key: <WORKSHOP_INTERNAL_API_KEY> ＋ X-Provider-Source: text**

| 字段 | 类型 | 必填 | 约束 |
|---|---|---|---|
| requestId | UUIDv4 | 全部 | 稳定 attempt ID |
| dispatchId | UUIDv4 | 全部 | 当前分发 epoch |
| executionId | UUIDv4 | 全部 | provider 当前执行实例 ID |
| event | claim/running/delivering/succeeded/failed | 全部 | 严格按允许状态迁移 |
| requestSha256 | string | claim | 已规范的四字段不可变输入摘要 |
| progress | number | 可选 running | 0..1，唯一可选快照，不是进度流 |
| files | Artifact[8] | succeeded | 一 GLB 或 URDF ZIP + 七 PNG，exact allocated keys；无 receipt |
| errorCode | string | failed | 稳定英文机器码 |
| errorMessage | string | failed | Provider 错误描述，无堆栈、密钥，整體回执/回呼64 KiB；平台用安全首行≤512字供使用者查看 |

**事件示例（输入/输出示例仅为结构校验，并非实测生成文件）**
**claim**

```json
{
  "requestId": "3f837f9a-de59-460d-a899-f66be787b366",
  "dispatchId": "b721c2f1-c3aa-45ad-9f03-557f76c1f031",
  "executionId": "4da7f7fa-a8aa-4efc-9bd5-491b4e96cd30",
  "event": "claim",
  "requestSha256": "a98b4a46f28778b726f5be21541458dd5d1ed9c44977df47e06b340a7bbcdfbd"
}
```

**delivering**

```json
{
  "requestId": "3f837f9a-de59-460d-a899-f66be787b366",
  "dispatchId": "b721c2f1-c3aa-45ad-9f03-557f76c1f031",
  "executionId": "4da7f7fa-a8aa-4efc-9bd5-491b4e96cd30",
  "event": "delivering"
}
```

**succeeded**

```json
{
  "requestId": "3f837f9a-de59-460d-a899-f66be787b366",
  "dispatchId": "b721c2f1-c3aa-45ad-9f03-557f76c1f031",
  "executionId": "4da7f7fa-a8aa-4efc-9bd5-491b4e96cd30",
  "event": "succeeded",
  "files": [
    {
      "key": "robotic_workshop/3d_workbench/T001/2026/12/23/assets/A001/robot.zip",
      "bytes": 520000,
      "sha256": "0000000000000000000000000000000000000000000000000000000000000000",
      "contentType": "application/zip"
    },
    {
      "key": "robotic_workshop/3d_workbench/T001/2026/12/23/assets/A001/previews/front.png",
      "bytes": 8600,
      "sha256": "1111111111111111111111111111111111111111111111111111111111111111",
      "contentType": "image/png"
    },
    {
      "key": "robotic_workshop/3d_workbench/T001/2026/12/23/assets/A001/previews/back.png",
      "bytes": 8600,
      "sha256": "2222222222222222222222222222222222222222222222222222222222222222",
      "contentType": "image/png"
    },
    {
      "key": "robotic_workshop/3d_workbench/T001/2026/12/23/assets/A001/previews/left.png",
      "bytes": 8600,
      "sha256": "3333333333333333333333333333333333333333333333333333333333333333",
      "contentType": "image/png"
    },
    {
      "key": "robotic_workshop/3d_workbench/T001/2026/12/23/assets/A001/previews/right.png",
      "bytes": 8600,
      "sha256": "4444444444444444444444444444444444444444444444444444444444444444",
      "contentType": "image/png"
    },
    {
      "key": "robotic_workshop/3d_workbench/T001/2026/12/23/assets/A001/previews/top.png",
      "bytes": 8600,
      "sha256": "5555555555555555555555555555555555555555555555555555555555555555",
      "contentType": "image/png"
    },
    {
      "key": "robotic_workshop/3d_workbench/T001/2026/12/23/assets/A001/previews/bottom.png",
      "bytes": 8600,
      "sha256": "6666666666666666666666666666666666666666666666666666666666666666",
      "contentType": "image/png"
    },
    {
      "key": "robotic_workshop/3d_workbench/T001/2026/12/23/assets/A001/previews/iso.png",
      "bytes": 9200,
      "sha256": "7777777777777777777777777777777777777777777777777777777777777777",
      "contentType": "image/png"
    }
  ]
}
```

**failed**

```json
{
  "requestId": "3f837f9a-de59-460d-a899-f66be787b366",
  "dispatchId": "b721c2f1-c3aa-45ad-9f03-557f76c1f031",
  "executionId": "4da7f7fa-a8aa-4efc-9bd5-491b4e96cd30",
  "event": "failed",
  "errorCode": "GENERATION_FAILED",
  "errorMessage": "Model generation did not complete."
}
```

**成功/失败 ACK**
**grant**

```json
{
  "code": 0,
  "message": "Success",
  "data": {
    "requestId": "3f837f9a-de59-460d-a899-f66be787b366",
    "dispatchId": "b721c2f1-c3aa-45ad-9f03-557f76c1f031",
    "executionId": "4da7f7fa-a8aa-4efc-9bd5-491b4e96cd30",
    "granted": true,
    "state": "accepted"
  }
}
```

**ack**

```json
{
  "code": 0,
  "message": "Success",
  "data": {
    "requestId": "3f837f9a-de59-460d-a899-f66be787b366",
    "dispatchId": "b721c2f1-c3aa-45ad-9f03-557f76c1f031",
    "executionId": "4da7f7fa-a8aa-4efc-9bd5-491b4e96cd30",
    "event": "succeeded",
    "applied": true,
    "state": "succeeded"
  }
}
```

**failure**

```json
{
  "code": 409,
  "message": "Dispatch is no longer eligible for execution.",
  "data": null
}
```


**最小必要的正确性机制。** 所有来源共用一个 D 路由、一次原子 claim 和记账事务；无需新的 callback event 表。經 X-API-Key 核驗的 X-Provider-Source 和 PG sourceType 匹配；单纯传对 UUID/摘要无法代替身份。拒絕宣告 text 來源的回呼對 image/video 任務執行 claim 或 terminal；共用密鑰只能認證私網信任域，不能識別個別服務，仍需網路隔離與 PG 來源、dispatch、execution 檢查。receipt recovery 同樣以共用私網密鑰及既定來源核驗。
1. claim 仅当前未撤销 epoch、发送记录、摘要一致，首次需在 grant deadline 内；同活跃已授权且未释放实例完全相同重送可在原 deadline 后重放 grant；其它 409/禁止开跑。已授权计算未知，不得自动换 ID 或重新分发。
2. running 至多一个可选进度快照。delivering 只在真正结束计算且释放 provider 对应的生成资源后发送；如果还在使用 key、tool 或生成处理，不提前释放。真实 stop 可使 PG permit 一次释放，但用户仍看到 running 直至交付完成验收。
3. terminal 严格 wire schema 不合法→422/no release；身份与结构合法且当前执行真实停止→事务保存真实终态、release once、安排 verify 后立即 ACK。语义错误（例如分配键/角色不匹配、重复 key 不同元数据、实际 hash/MIME/模型内容不符）不能发布，进入 DELIVERY_INVALID；对任何未经分配的 key 不发 HEAD/GET。终态 callback ACK 仅说明状态已提交，不是八对象验收完成。
4. 重送按 id+event+规范摘要（文件按 key 加规范内容 tie-breaker 排序），完全相同返回原持久 ACK。只允许同授权实例的迟到 running/delivering applied=false，不倒退状态。矛盾 terminal、不同 executionId 或旧 attempt 409；claim 不可在 terminal/delivering 后返回 grant。
5. transport、429/503 的同事件重送采用 5/10/20/40/60 秒+jitter；永久404/409/403停止重试并告警；422只修复可安全修复的原请求，确知已停止且无矛盾 receipt/既存 terminal 时可真实 failed/DELIVERY_INVALID，绝不新建 executionId。持久 terminal receipt 后可停止直接重送，由平台异常核对；否则只要上游活着持续有界退避直到有效终态，失败告警，不因计时虚报释放。

## 5. 嵌套数据结构及验证边界
### TextOptions
| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| format | glb / urdf | 否（历史） | 新任务后端固定传 urdf，实际为标准 ZIP；glb 或缺省旧值只为已受理历史任务相容 |

### TextInput
| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| prompt | string | 是 | PG 保存的规范原文，长度1..32000 |
| options | TextOptions | 是 | 新任务固定 {"format":"urdf"}；历史任务保留原受理规范 payload，不添加私有品质记录到上游 input |

### Output / OutputViews
| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| bucket | string | 是 | 私有 bucket，长度3..63 |
| modelKey | string | 是 | 分配的 GLB/ZIP 完整键，长度1..1024 |
| views | OutputViews | 是 | front/back/left/right/top/bottom/iso，全部是指定完整键，互不相同 |
| receiptKey | string | 是 | attempt 专属私有终态回执完整键，独立于模型/视图 |
### Artifact
| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| key | string | 是 | 分配对象键，非 URL，长度1..1024 |
| bytes | integer | 是 | 1..32MiB；PNG ≤8MiB |
| sha256 | string | 是 | 小写十六进制64 |
| contentType | enum | 是 | model/gltf-binary / application/zip / image/png |

回调规范要求恰好一个 model MIME（GLB 和 ZIP 二选一）以及7张 PNG，共8项。Text 真实 allocated format 与实际 MIME 一致才是语义验收；Image 来源 callback 继续严格使用 Image schema，ZIP 是来源级 wire-invalid，422且不释放；Text 允许 GLB/ZIP 二选一，若实际 allocated 格式不匹配则是已真实停止的语义交付失败，释放后 DELIVERY_INVALID。内部 receipt 对账函数同样必须由该来源的 Worker 传入可信来源，不绕过来源校验。

### JobSummary

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `jobId` | string | 是 | 不透明 ID，区分大小写；长度≥1；长度≤128 |
| `attemptNo` | integer | 是 | ≥0；≤2147483647 |
| `phase` | uploading / upload_failed / queued / running / pending_review / failed / saved / discarded | 是 | 见业务规则 |
| `progress` | number | 条件/可选 | 仅真实可知的进度；未知省略；≥0；≤1 |
| `errorCode` | string | 条件/可选 | 稳定英文机器错误码；长度≥1；长度≤64 |
| `name` | string | 是 | 模型显示名称，系统加 SINGLE- 前缀（生成单体）；长度≥8；长度≤135 |
| `sourceType` | image / video / text | 是 | 公共任务实际来源；文字创建见本文件4.2.1 |
| `createdBy` | string | 是 | 不透明 ID，区分大小写；长度≥1；长度≤128 |
| `createdAt` | string (date-time) | 是 | UTC RFC 3339，Z 结尾 |
| `updatedAt` | string (date-time) | 是 | UTC RFC 3339，Z 结尾 |
| `canRetry` | boolean | 是 | 后端给出的当前可重试操作权限与条件 |
| `availableViews` | View[] | 是 | 与 JobDetail 相同：固定顺序、仅已核验的 6/7 视图或不可读时空数组 |

### PhaseSummary

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `uploading` | integer | 是 | ≥0；≤2147483647 |
| `upload_failed` | integer | 是 | ≥0；≤2147483647 |
| `queued` | integer | 是 | ≥0；≤2147483647 |
| `running` | integer | 是 | ≥0；≤2147483647 |
| `pending_review` | integer | 是 | ≥0；≤2147483647 |
| `failed` | integer | 是 | ≥0；≤2147483647 |
| `saved` | integer | 是 | ≥0；≤2147483647 |
| `discarded` | integer | 是 | ≥0；≤2147483647 |


## 6. 双方生产实现机制（设计要求，不是已完成 V2.4 代码）

### 6.1 部署与并发配置
```mermaid
flowchart LR
    B[Browser] --> P[Workshop API]
    P <--> DB[(PG jobs / attempt / job_runtime_config)]
    W[Text Worker N replicas] <--> DB
    I[Image Worker M replicas] <--> DB
    W -->|short execute POST| S[Text2CAD private Service]
    S --> T[Text Pod A: concurrent jobs]
    S --> T2[Text Pod B: concurrent jobs]
    T --> K[Provider key scheduler]
    T2 --> K
    K --> L[LLM API / allowed tools]
    T --> MIO[(MinIO private)]
    T2 --> MIO
    T -->|trusted callback D| P
    T2 -->|trusted callback D| P
    P <--> MIO
```

| PG scope | 语义 | 初始建议/限制 |
|---|---|---|
| global.max_active | 全平台实际未释放生成名额安全上界 | 按两类服务能力及 PG 资源共同配置 |
| text.max_active | Text2CAD 所有正在生成的任务总数 | 初值2供联调，实测 key 容量后热调；不依赖 Text Pod数量 |
| worker_max_active | Image 兼容已有 Worker 上限；Text callback 不以它作为 provider 业务容量 | Text Worker HTTP I/O 有界技术 semaphore，不长期占用连接，不绑定 Pod |
| execute_deadline/grant_window | 短分发&授权 | 40/45s，前者<后者 |
| AP generation timeout / reconcile grace | 已授权无终态的异常对账 | Text 1800s + 60s 寬限，最終逾時失敗並釋放平台名額 |
| admission_open | 控制新任务派送 | text/global 各自可关闭，现行固定 callback_v24 |

用户下修总量时不终止在途任务，不超发新的任务；提升额度前需验证 provider key 容量。按 PG 当前时刻，以同一 global/source 锁统一计量。正式生成统一使用 callback_v24。

### 6.2 PG 设计：现行10张业务表，不新增分发表

以 [Workbench_PG_Schema.md](Workbench_PG_Schema.md)（0023，10 表 / 134 欄）为权威。`generation_jobs.id` 是业务 Job；`request_id` 是前端提交幂等 ID；`job_execute_log.id` 是正式 attempt，兼为生成服务 `requestId`。自动重派不新增 attempt（仅在无 claim 时更新 `dispatch_id`、`dispatch_retry_count`）；手动重试才新增 attempt 和独立储存键。

| 表 | 现行责任 |
|---|---|
| generation_jobs | team_id、source_type、input_payload、提交去重、真实输入生命周期。 |
| job_execute_log | attempt_no、state、admission_worker_id、admitted_at/released_at、lease_token/lease_until、dispatch_id/dispatch_deadline、execution_id/claimed_at、dispatch_retry_count、busy_since/last_busy_at、execute_fingerprint、callback_receipt、reserved_output_keys、due_at。callback_receipt 保存事件 digest/ack、终态 payload 和固定 deadline 快照，不新建历史日志表。 |
| job_runtime_config | global/image_video/text 行；max_active、worker_max_active（仅 Image/Video）、admission_open、cooldown_until。现行无滚动分发窗口栏位或 provider_protocol。 |
| job_runtime_config | 各來源最大自动重派次数、线性退避，global BUSY 告警及 cooldown；与前端互动重试分离。 |
| assets / team_assets / file_ops | staging、pending_review、saved/discarded；独立 owner 关系，经过八对象实际验证才发布。清理仅 exact keys，保护已保存资产及新 attempt。 |

事务锁顺序为全域只读配置（首次 claim/admission）→ global runtime → source runtime → Job → 当前 attempt；必要时重验 team/member/admin（未授权首个 claim）及资产写入。Worker 只在无 claim 时重派；已授权任务按 Image 600s／Text 1800s 生成期限、最多 120s（不延長原期限）的交付、最终 60s 对账宽限及成功 callback 后 120s 验证期限处理。两个 receipt 精确读取均失败时，PG 原子终止并释放逻辑名额，不能视为物理算力停止。回调与 timeout 在同一 PG 锁内核对固定截止：宽限结束后拒绝新直接事件；已接受的完全相同事件可幂等重放。最终对账仅接受从同一次 MinIO GET 取得、LastModified 不晚于固定结束时间的权威终态 receipt，重新核对当前 dispatch/execution 和 Worker 租约；PG/MinIO 须同步时钟（S3 时间精度为秒）。已 platformTimeout 禁止复活。晚到匹配终态仅清理旧 attempt 分配的结果对象，失败由每日 GC 兜底。既有 AI API 与消息格式不变。

无效 job_runtime_config 正式策略暂停新派送；未送出的 reservation 或已过授权窗口且未 claim 的旧派送，可安全以 DISPATCH_POLICY_INVALID 终止。已授权任务的 callback、对账和固定截止终止不依赖该退避配置。

当前模型端 `claim` 及终态必须严格匹配 source、requestId、dispatchId、executionId；同事件、同 digest 重放原 ACK，不同内容或旧 epoch 拒绝。Worker lease token 仅管理本平台处理所有权，不表示 provider 物理停止。`due_at` 是最早工作时点，现行空闲扫查 60s，实际派发可因轮询与配额稍后；无固定等待下一分钟的额外规则。

### 6.3 Workshop Worker / Backend 异常
| 情景 | 正确处理 |
|---|---|
| Text/global 配额不足 | 不调用 provider，無任務時每60秒輪詢；释放后主动竞争 |
| 明确未受理 busy（包括 key 暂无容量） | 未授权 CAS 退回 queued，同 requestId/新 dispatchId；最多三次自動重派；耗盡即失敗並釋放暫佔名額 |
| API key 请求 429/耗尽 | provider 内部处理/真实失败后 callback，已授权则 Workshop 不重复派发 |
| ACK 丢失 | PG grant 权威：未授权过窗口撤销且依重試上限決定重排或失敗，已授权保留 |
| 进程 crash、callback 失联 | 对账精确 receiptKey；存在有效标记走同一事务；缺失/损坏 unknown；最終 cutoff 平台 failed/release，不聲稱 provider 真實停止 |
| 真实 failed | 停止 provider 全部实际生成与未来写入、一次释放；保留 PG 输入，用户可明确重试 |
| 文件验证失败 | 真实终态 permit 已释放；DELIVERY_INVALID，不发布，按安全条件后清理 |
| 拒绝跨 source 或 stale | 可信来源 PG binding 拒绝；错误告警，不影响当前 attempt |
| 人工恢复 | 受限审计 runbook/CLI，receipt 优先，独立证明特定执行永不恢复计算/写入，操作留痕、同事务 CAS |

### 6.4 Text2CAD 同事实现清单
- 提供私网 POST /api/text2cad/v1/generation/prompt-check，独立检查 I/O 并发与 API Key 配额；返回 stage/passed/feedback（Markdown string），只在看過最後規格且 Y 後通過；前端提供完整歷史，平台驗證 schema 與權限，真實失敗不可偽造通過。
- 提供约定私网 POST /api/text2cad/v1/generation/execute，短时间响应，后台并发生成。不同 Pod 可同时处理多个 job；不得把每 Pod1 当成强制架构限制；但必须有本地 CPU/内存/临时空间及 provider API key 资源预算，不能无限启动线程。
- 未授权不调用模型/API key/执行工具；claim 前如确定受理不了返回明确 busy，取得授权后持久事件与真实停止证据。多个重复候选仅一个执行获得原子许可；任何旧 epoch 都不能启动。
- 以 actual received payload 计算 checksum，遵循重复请求语义；SDK/LLM API-key 密钥由 provider 秘密配置和轮换，Workshop 不接触。
- 新任务真实生成标准 URDF ZIP；旧已受理 GLB 按原格式兼容、完成尺寸/mesh/默认关节姿态检查，七视图真实渲染，不把生成过程调用平台 Render Service。严格按已分配 keys 条件创建，成功 receipt 后 callback；failed 在物理停止之后。
- 安全运行生成过程：工具/脚本权限最小、限制资源及执行时间、禁止任意网络/主机读写；用户 prompt 不可越权。真实 provider 生成质量、并发、故障以及安全配置均是联合验收内容。
- 无需共享 provider PG 或新队列表。provider 可以按自身能力选择现有持久执行系统；即便 provider 重启也不能用旧 executionId 重新执行已授予任务，必须依约定终态恢复或人工对账。

### 6.5 可观测性及容量验收

| Workshop | Text Provider |
|---|---|
| global/text active/queued/unknown/delivering/verify | API key 容量及实际在途请求、调用 429/timeout |
| 窗口计数、BUSY/claim/terminal、HTTP延迟 | 生成耗时、工具执行/沙箱资源、每 job LLM 调用数/TPM/RPM |
| receipt 缺失/无效、八对象验证错误、队列等待 | 格式拒绝、ZIP 依赖闭合、真实七视图生成耗时 |
| PG 锁/连接池、异常告警与人工恢复 | Pod/进程 CPU 内存/临时盘峰值、优雅下线 |

低基数 source/outcome/phase 指标和受限结构化日志，不报告 prompt、密钥、原始模型。没有真实 key/实际模型 provider 压测的数据不得宣称已达到特定 RPS/容量。等同 Image V2.4 外部安全 gate，正式启用须实际私网身份及故障恢复验收。

### 6.6 三仓实施对照（待设计审查后实施）
| 仓库 | 修改范围 |
|---|---|
| API | text-create 同路徑兩種 JSON 請求：無狀態 PromptCheck verdict 與正式生成；前端固定 URDF；正式請求 receipt 冪等；callback_v24、scope checks，配置/adapter、manifest 格式匹配、prompt 安全与错误；复用真实 verify/receipt/GC；新增实际并发边界测试 |
| Frontend | Text create 请求保持 lowerCamelCase/既有路由；显示真实七 views；错误统一 Axios；不显示格式选择、单按钮检查并自动入队／原地建议、真实等待追逐机器人动画、联动关节编辑，无下载；旧六兼容 |
| Render | 继续使用 Stage1 可用 GLB/URDF ZIP+七视图用于用户编辑/导入/保存，Text Provider 生成不依赖平台 Render；Workbench Verify 不新增原生 Render 依賴，實際幾何相容以編輯入口為準；第三阶段独立设计完整 Render API |

## 7. 迁移与联合验收（冻结前）
### 7.1 版本与切换
現行 runtime 僅支援 callback_v24，不再持有舊 provider 協議欄位或滾動分發窗口。歷史資產格式與合法正式 Job receipt 保留相容。新 Text 提交需配置可用 Text provider；PromptCheck 私網端點單獨配置、獨立容量與傳輸超時。正式部署前由同事完成實際 API、回調、MinIO、資源配額及硬截止驗收。切換前暫停新派送、排空已授權工作，變更配置後恢復。

### 7.2 必测矩阵
| 场景 | 验收 |
|---|---|
| PromptCheck question/confirm/passed、Y/N、歷史篡改、異常/逾時10–60s／300+s、並發同 requestId、權限變更 | 僅可信 confirm + Y + passed 建立一次固定 URDF Job；沒有虛假百分比、无 DB 连接／生成许可等候，原收据优先，失败不建任务；18语系／移动端／演示 |
| 多 Worker/多 Text Pod、每个可并行多个任务，配置为2/4/其他 | PG global+text active **从不超发**（合法降低上限仅 drain）；不按 pod=1 计数；同 worker 可处理多个 dispatch |
| Image 與 Text callback_v24 同時生成 | 共享 PG global 活躍容量，分來源上限獨立，無雙重執行 |
| provider preclaim BUSY / 429 / timeout、ACK 丢、重复 claim | 权威 PG claim、同 epoch、防重、保留未确认许可，不忙循环 |
| 已授权 LLM 429、工具失败、worker/provider 崩溃、强杀 | Provider 真實資源未停止不得釋放實體容量；Workbench 於固定截止及 60 秒寬限後無有效終態則原子 failed、撤銷邏輯名額，允許手動重試。 |
| 中文/日文/英文 prompt，emoji（合法 Unicode astral）、组合附标、CR/LF/tab，32000边界，非法输入/重复 JSON | 两端 checksum一致、精确幂等、无代码执行/日志泄露 |
| GLB、URDF ZIP、有 mimic joint/GLB visual/STL collision、多关节 | 平台实际完整模型验证＋七图片、关节编辑与尺寸；错误 ZIP 和安全边界明确拒绝 |
| ZIP错格式、缺 mesh/多 URDF根/路径穿越/超限、bad SHA/重复key | 没有不完整资产、非法键不读取，真实停止许可只释放一次 |
| callback source spoof、浏览器直接访问、旧 attempt/跨队、其他来源 | 明确拒绝，不泄露模型/IP，不改变 PG state |
| PG/MinIO断线、receipt race、重放、一致性 | 写入一次、真实状态不倒退、幂等保存/废弃 |
| 用户 UI 保存/废弃，真实六七兼容，滚轮、失败重试 | 指定最新 attempt/实际可读视角，原任务不新增记录 |
| migration drain 和回滚 | 現行 callback_v24；相容存量資料，持久容量不超發 |
| 真 key/provider staging、容量+故障/强杀+外部安全验收 | 生成算法与资源实测、真实出图；未测不可宣称 PROD |

**V2.4 安全加固補充：** 公開 Workshop API 可選擇 `X-Expected-Workspace-Id`（canonical、非 nil、全小寫 UUID），僅在不提供 `X-Workspace-Id` 的隱式隊伍範圍使用；兩者並存／重複／非法為403，有效 UUID 與官方當前預設隊伍不一致（含無可用隊伍）為409，要求重新取得 access/context。此標頭只檢查，不授權、不切換隊伍。JSON body 以20秒總接收期限、公共16／私有 callback 4 個接收槽控制慢速／不完整請求，超時 HTTP408，容量滿 HTTP429；接收槽於實際 handler 執行前釋放，與生成任務或長 I/O 無關。新 Text/Image 交付的靜態 PNG 不限制固定寬高或 RGB/RGBA 色彩模式；每張 ≤8 MiB、每軸 ≤8192、總像素 ≤16,777,216（沿用 Gallery 既有解碼預算），任務驗收與已儲存 AI 資產檢視共用實際解碼規則：拒絕 APNG、CRC 不符及 IEND 後殘留內容；原本私有 Render request-aware frame 規範不放寬。

## 整合實測補充（2026-12-24）

已在本機真 HTTP／PG／MinIO／Render 使用合成 Checker 完成 12 秒等待、品質不符與失敗不入列、實際逾時同 ID 重試、固定 URDF ZIP 與七圖驗收；完整 API Release Gate 290/290（零失敗／跳過）。真實 built Chromium 完成 10 秒檢查動畫、建議修正與遺失實際收據後安全重放。此證據不是正式生成上游、SSO 或 K8s 驗收，部署前仍須確認雙閘門、Ingress timeout 及容量。


### 工作台任務刪除與排隊取消（Workbench-only）

- `POST /api/workbench/v1/job/delete` JSON：`{"jobId":"<UUID>","expectedAttemptNo":1,"expectedPhase":"pending_review"}`；上傳失敗可填 0。回傳 data `{"jobId":"<UUID>","deleted":true}`。僅終態（upload_failed、failed、pending_review、saved、discarded），須隊伍寫入權限；已報名資產不可刪。成功立即自任務清單隱藏，保留 PG tombstone、request/attempt IDs 及 callback fence。重送同一刪除不復活。未保存的候選與中間檔交由現有 GC 精確 key 清理，顯式刪除不等待普通 90 日候選保留期但仍遵守 orphan grace；receipt 保持既有留存。已保存資產僅邏輯刪除，檔案及來源保留，組裝獨立 pinned 檔不受影響。
- `POST /api/workbench/v1/job/cancel` 同 JSON（attemptNo >=1，expectedPhase 必須 queued）；回傳 data `{"jobId":"<UUID>","attemptNo":1,"cancelled":true}`。只取消尚未獲得派送許可的 queued，標記 failed/QUEUE_CANCELLED、不可重試；可隨後刪除。對正在 dispatching/running/verifying 的工作不提供停止，無新增 Provider wire。競爭狀態、attempt 或 expectedPhase 不匹配回 409，已刪除原提交 requestId 不會新建任務。
- job/list、job/detail 的 `canDelete`、`canCancel` boolean 由後端依即時狀態、資產及寫入權限決定；前端顯示前述操作，正式呼叫仍在交易內重新檢查。
