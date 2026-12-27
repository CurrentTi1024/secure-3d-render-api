# Robotic Workshop V2.4 系统架构与 PostgreSQL/MinIO契约

**版本状态：** 以四份独立V2.4接口文档为规范权威：Image2CAD、Text2CAD、Render、Workshop Platform。此为唯一现行设计；旧设计保留于 Git 历史。七服务架构图（Mermaid/SVG）与PG九张核心表及两张辅助表ERD见同目录。Stage4 migration0007在既有表增加观察水位；0008 增加裁切短期意图表；0009 增加 PromptCheck 短期可信對話表（9 張核心表＋2 張輔助表），不新增隊列/獨立 dispatch 表。外部正式官网、两生成服务的真实合同联调和目标环境资源为独立上线门槛。

## 七个服务边界

| 服务 | 主要职责 | 权威 / 不承担 |
|---|---|---|
| FrontEnd | React/Axios、工具入口、任务6/7视角、Canvas2D、组装、量测UI、Admin配置 | 不接触模型原始几何、S3 secret、生成服务内部状态；报名只衔接正式官网 |
| Backend API | 真实SSO和workspace、PG任务/资产、校验MinIO、Render私网调用、shared-secret callback with PG source fence | 官方身份来源、模型执行调度不由API伪造 |
| Image2CAD Worker | PG global+image预占、原子dispatch、短execute ACK、异常receipt核对 | 不持GPU token/长HTTP等待到完成；不负责实际模型生成 |
| Text2CAD Worker | PG global+text总capacity、短dispatch、callback/receipt | 无provider Pod=1限制，不占worker永久slot；LLM API key scheduler由Text provider负责 |
| Render Service | VTK OpenGL offscreen native；GLB/URDF/ZIP/7z解析、FK、姿态/尺寸、精确pick/measure、展示LOD、6/7图 | 同步私网HTTP、有界准入；不连主资产PG/MinIO，不另建job queue。可选derived cache只在部署隔离 |
| Image2CAD Service | 图片视频分割、真实一Pod一生成、claim后计算、生成真实GLB和7PNG | 无共享PG；多Pods经claim防重，provider本地资源门闩 |
| Text2CAD Service | 無狀態多輪 PromptCheck、已確認 Prompt→URDF ZIP，多生成并发、API key预算、claim后真实计算/沙箱、7图 | 不设每Pod=1；key总预算由提供方控制，无依赖共享Workshop数据库 |

**核心数据链路。** 官網Gateway公开精确批准的C和Image交互路由，只有同源已认证请求可进入。所有业务路径POST。两个生成worker以同一job_execute_log attempt为权威身份、固定源+global窗口短分发，provider通过认证私网callback claim获得实际开始权，终态权威stop后一次释放名额；MinIO已分配输出完整校验后进入pending_review；失联exception-only read精确receipt而非扫对象列表。Image与Text生成服务直接生成七真实图，不调用Workshop Render。Render仅为用户编辑、库素材入库验收提供同步渲染。

## PG 九張核心表與兩張輔助表 / migration
核心schema `workshop`。当前 V2.4 migration0004在job_execute_log/job_runtime_config补dispatch/receipt/rate/window；0005实际六/七视角兼容和downgrade guard；0006将Text独立protocol/admission scope加入同配置行；Stage4 migration0007仅在workspace_role_grants增加`observed_at`时间顺序字段（实际schema以最终migration为准）。仍九张核心 domain 表；GLB 0008 新增短期裁切意图輔助表，0009 新增短期 PromptCheck 對話輔助表，不以額外隊列表重複權威。
| 表 | 权威职责 |
|---|---|
| team_workspaces | 離線權威名單匯入；teamId 對應 workspace、teamName、member_nt、roster_revision、is_active |
| workspace_role_grants | 官网Admin已观察授权/撤销，negative guard和observation watermark；非独立身份来源 |
| generation_jobs | 用户任务、workspace、标准化input、状态决策；用户重试同job |
| job_execute_log | 每次正式attempt一行，stable requestId=此id，dispatchId每次preaccept epoch、executionId实际实例、安全grant与terminal、fence/lease、admit/release、receipt_key，requested_by 與 nullable readonly_bypass_admin_grant_id FK（0011） |
| job_runtime_config | global/image_video/text，总量与时间窗口、独立source protocol/admission gate，Text不限制provider Pod单笔 |
| assets | team模型/assembly的逻辑ID、状态、revision、真实6/7分配key、manifest及独立source依赖 |
| robot_library_assets | Admin 共享目錄／metadata 修改、vendor/category、manifest、可見及軟刪、revision 與 mutation receipt |
| common_configs | public vendor/category字典（普通用户只安全投影）、其余Admin配置，不保存Secret |
| asset_write_ops | 保存候选/fence/lease、原manifest/target manifest、原子pointer切换、失败恢复与GC |
| surface_cut_intents（輔助） | 短期裁切意圖、workspace/actor/版本及伺服器 recipe |
| prompt_check_conversations（輔助） | workspace/actor/conversationId、模型名稱與語系、最近 requestId / request_ids / input_sha / history_sha / response、24h 滾動到期。只保存最新可信回覆與歷史摘要，不保存完整歷史。 |
请查看 `workshop-pg-v2.4-erd.mmd` 和 SVG。ERD仅列关键字段，不替代Alembic DDL。真实PG全量迁移测试及版本回滚须止旧writers、拒绝会清除已用证据的downgrade。

## MinIO真实路径（私有 bucket）
以实际配置bucket；team使用全局唯一official team id，日期UTC+08。根路径ASCII，前端只见asset ID/revision与可用的PNG视角：
<pre>
robotic_workshop/
  3d_workbench/{teamId}/{YYYY}/{MM}/{DD}/
    jobs/{jobId}/attempts/{attemptId}/receipt.json
    assets/{assetId}/
      model.glb | robot.zip | model.{format} | assembly.json
      previews/{front,back,left,right,top,bottom,iso}.png
      dependencies/...      # assembly retained source pins
      ops/{opId}/...        # immutable candidate set for overwrite
      create/...            # service-assigned creation candidate
  robot_library/{vendorSlug}/{categorySlug}/{assetId}/
    model.{format}
    previews/{actual views}.png
    metadata.json
    render.glb              # optional internal derived; never authoritative source
</pre>
以上各分支是不同来源/候选生命周期示意，具体模型文件与candidate路径按服务端分配的真实 manifest；不要求每个asset同时存在所有示例文件。Image原生成输入/media及selection的指定对象键由PG分配；交互分割临时Mask不当作永久资产。Text prompt存PG input_payload，不使用媒体expiry。生成provider只写自己的assigned eight result objects和private receipt session，不从对象key推导权限。软删除只隐藏用户可读逻辑，不物理删除模型；编辑逻辑覆盖同assetId，通过完整候选→PG CAS，旧bytes只有无当前或assembly引用、过安全期后清理，并不提供用户可见历史版本。源被覆盖/软删，已保存assembly利用自己独立pins仍合法读。PNG是唯一浏览器图片对象内容。

## 任务状态与并发
```mermaid
stateDiagram-v2
 [*] --> queued
 queued --> submitting: PG atomic reserve global/source
 submitting --> queued: explicit preaccept busy / ungranted expired
 submitting --> running: authenticated claim
 submitting --> reconciling: ACK lost or ambiguous
 reconciling --> queued: proving no grant, revoke epoch
 reconciling --> running: existing claim remains
 running --> delivering: actual compute/key resources released
 running --> verifying: succeeded terminal
 delivering --> verifying: succeeded terminal
 running --> failed: verified terminal fail
 delivering --> failed: verified terminal fail
 verifying --> pending_review: full model and 7 PNG verified
 verifying --> failed: delivery invalid
 pending_review --> saved
 pending_review --> discarded
```
active以app实际已预占且未权威释放permit计数，不是HTTP连接数量。Image provider每Pod一个真实生成资源slot，Text provider实际key capacity的aggregate cap。严格source身份、claim前权威grant、短重送窗口、stable attempt ID、dispatch epoch和execution instance，unknown保持permit，明确终态物理结束才release once。正式队列入口/模式切换遵循对应文档；V2.3 receipt兼容默认不切换，旧可读6图不伪造iso。
## 测试与部署
具体证据请参阅 Workshop_V2.4_Execution_Plan.md 和各接口文档review / validation、Render实际G5 raw报告。真实机器4×1CPU/1GiB/inflight1 1RPS60/60及2RPS177/180（3受控HTTP503），峰值触1GiB，无已测生产余量，建议目标2GiB内存与保证CPU并重测。实际正式上游/身份/网关/TLS/IAM/K8s/GPU/长soak不是已完成的本机合成测试。源代码合并不等于正式环境发布；新callback及strict mode按部署review和开关独立启用。

最新 2GiB 實測（2026-12-24，4 replica × 1CPU/2GiB）：兩個密集 GLB 1 RPS 60/60、p95 1460ms；2 RPS 167/180、p95 2256ms，最高 cgroup 峰值 1167.3MiB。混合真實廠商 URDF＋合成機台 GLB：0.5/1/2 RPS 分別 18/20、23/40、26/80 成功，其他為受控 busy。增加 RAM 提供餘裕但不證明速度提升；CPU 與 cold scope 仍是瓶頸，不放寬現行 exact 1M/場景 1.5M 與 display 3M→1M 面數上限。主機 GPU 未用於此回合；正式 Fab、目標 K8s 仍須壓測。完整數據見 Render repo docs/verification/render-2g-capacity-20261224.md。

### 部署配置与切换门槛
- 延用现有 deploy/v2.4 基础部署样板（API + 两个 Worker 容器；副本数可配置）、独立 Render；部署前执行受控 Alembic upgrade head 至 0011_admin_readonly_bypass，备份/恢复与旧资料迁移 preflight 按该目录 README。
- Image/Text 各自通过 `IMAGE_CAD_PROTOCOL` / `TEXT_CAD_PROTOCOL`（默认 `receipt_v23`）和 PG `job_runtime_config.provider_protocol` 协调切换；API、同 source Worker 和PG配置必须一致。先关闭该source admission并确认无未终态许可，完成对方真实claim/terminal/receipt、幂等、忙碌与故障验收后再以变更窗口切换至 `callback_v24`；不同source可独立切换。
- 私網認證：私網服務之間使用唯一 X-API-Key 頭；production（預設）須 32..512 ASCII URL-safe [A-Za-z0-9_-]，正式環境僅有兩個互不相同的值：WORKSHOP_INTERNAL_API_KEY（私網服務共用）與 IMAGE_CAD_BROWSER_API_KEY（公開 A-only）。明確 development 才可各自使用 test-internal、test-browser 或強密鑰，禁止互換。Vault 同步/注入的 Secret 僅在實際必要服務透過 secretKeyRef 使用，不提交正式密鑰、不送瀏覽器、不記錄 header 值。回呼另需 X-Provider-Source: image_video 或 text，共同密鑰核驗、來源列舉及 PG source fence（共用密鑰不識別個別服務）；無效/重複/不匹配回 HTTP403。固定私網 HTTPS、精確路由、NetworkPolicy、官網 Bearer/portal gate 仍必要。來源 IP 或 CIDR 不再作應用認證。 `IMAGE_CAD_URL` / `TEXT_CAD_URL`採用真實上游地址，不得暴露到公共瀏覽器。六個 A 互動路由依既有 OAuth2 Proxy 登入／ACL 直接轉送 Image2CAD，前端以獨立公開 IMAGE_CAD_BROWSER_API_KEY（正式 runtime window.workshopDeployment.imageCadBrowserApiKey；VITE_IMAGE_CAD_BROWSER_API_KEY 僅限 development fallback）送 X-API-Key；非秘密或認證，不得替代私網 key；沒有 Workshop Backend relay。官網 token verifier 仍由 `WORKSHOP_IDENTITY_FACTORY` 對接，不得替換成測試 SSO。
- `WORKSHOP_RENDER_V24_STRICT` 默认0，正式Render版本和私网端到端一致性通过后设1；初始目标2GiB/Pod、1CPU保障、单native context admission，实测目标环境再确定副本与SLA。先通过已记录的真实压测/错误恢复及正式环境故障和长soak测试。
### Text2CAD 多輪需求引導（0009）
前端每輪送完整 messages；平台短交易驗證對話 id、scope/actor、最近 requestId 與歷史摘要，釋放 PG 連線後等待無狀態的私網 PromptCheck（通常 10–60 秒，沒有生成 permit）。question／confirm 只保存可信回覆，不建立 Job；最近一次真實 confirm + user y + 上游 stage=passed / passed=true 才重新授權並原子建立固定 URDF Job，Worker 只收到已確認的 Prompt。

`workshop.prompt_check_conversations` 欄位：id UUID PK、workspace_id FK、actor_nt、model_name、locale、last_request_id、request_ids（最多 65）、input_sha、history_sha、response JSONB、created_at、expires_at（24 小時滾動有效）；唯一 (workspace_id,actor_nt,last_request_id)，expiry index，逾期有界 GC。舊已受理 Job 持久收據仍以原 requestId 與指紋驗證重放。短期對話表非生成隊列，七 AP 不變；新模式缺少 checker 時拒絕新 Text 提交，正式上游、Gateway timeout、權限與故障測試是開啟條件。

### GLB 裁切短期意圖（0008）
新表 `surface_cut_intents` 以 workspace/actor 唯一，儲存 asset/revision、source/derived SHA、伺服器 recipe、result_faces、admin grant 及最多5分鐘的有效期限；預覽不建立可見模型版本，確定套用時重新授權並使用原有 asset_write_ops + CAS 原子覆寫，已保存組裝 pin 保留。裁切功能預設關閉，實體挖空未開放。核心九表與生成併發不變，PromptCheck 另以 0009 短期對話輔助表保護可信確認。

### 官網身份與離線隊伍名單（V2.4）
前端統一使用同源 Cookie，不自行設定 Authorization；OAuth2 Proxy 注入官方 Bearer，API 照常驗證。無手動 token 登入。官網正式驗證僅提供 NT、is_admin 與可選 name；舊 team_ids/default_team_id 不參與授權。API 對已匯入的 PG team_workspaces active member_nt 查詢 NT，預設第一個本人所属 active 隊伍（official_team_id ASC COLLATE C，id tie-break），多隊可切換，頂部顯示目前隊伍；無本人隊伍的 Admin 預設第一個可讀 active 隊伍，明確選擇目標後才可在 grant fence 允許下跨隊寫入；禁止代隊報名。無可用隊伍只可查 context，其他 C 路由 HTTP200 code=403，前端不顯示工具或 Robot Library。access/context actorName 可為 null。權威名單透過受控 CLI 檔案匯入：python -m workshop_api.roster_sync --file roster.json --expect-count 75（dry-run），確認後加 --apply 原子生效；逐隊 teamId/teamName/revision/memberNt/isActive，不新增 PG 表或公開匯入 API。參見 [名單匯入](Official_Roster_Import.md)。

### 參賽資格與唯讀政策（0010–0011）

沿用既有 9 張核心＋2 張輔助表，migration 0010 增加 team_workspaces.read_only boolean NOT NULL DEFAULT false，在 common_configs 種入保留組 workshop_policy、key read_only、value_json={"readOnly":false}；不新增競賽階段、時間或排程表。有效唯讀=非 Admin AND（全站 OR 隊伍）。Migration 0011 在 job_execute_log 增加 nullable readonly_bypass_admin_grant_id FK，記錄建立／重試時同一有效 Admin grant；worker 在唯讀下只接受仍有效且與 requested_by 相符的原 grant。舊任務不回填，不以 NT 或新 grant 推定過往授權。原有 active 名單仍是資格權威；淘汰的已參賽隊伍保留 active 與歷史，設定 read_only=true。無參賽資格獨立頁，非唯讀狀態。

```mermaid
flowchart LR
    G["common_configs 全站 readOnly"] --> P{"非 Admin 且 OR"}
    T["team_workspaces.read_only"] --> P
    P -->|"true"| R["唯讀：歷史、七視角、任務、Robot Library"]
    P -->|"true"| Q["未 admission 的非 Admin 或撤銷 grant 任務暫停"]
    P -->|"false"| W["依原 RBAC 允許寫入"]
    Q -->|"解除唯讀"| W
    I["已有 admission 的執行"] --> C["內部 callback／核驗／對帳照常結束"]
```

全站保留 row 及隊伍 row 由後端寫入／admission 交易持共享鎖，operator 更新等待已在關鍵交易中的操作完成；凍結後不允許非 Admin 的新寫入；已驗證 Admin 免除全站／隊伍唯讀，但仍核驗同一有效 grant、明確跨隊目標及 roster。Worker 在持有 policy 鎖並以 SKIP LOCKED 鎖住原有效 grant 時才可派發凍結中的 Admin 任務。共享資源亦允許有效 Admin 修改。外部生成已發送的任務不可擅自取消；內部安全回呼及資料核驗不受阻。OAuth2 Proxy 直接 A routes 無 PG 依賴，但 C 路由始終鎖定寫入，無法繞過持久化政策。官網唯一決定參賽提交日期；平台不複製此邏輯。操作流程見 [部署指南](../../deploy/v2.4/README.md)。

Robot Library 管理增加 /library/update 與 /library/delete，利用既有 robot_library_assets deleted_by/deleted_at、visible、revision、audit、receipt 欄位，不新增 migration。元資料修改不搬移原 MinIO path，不替換模型／預覽或變更已保存組裝 pin；軟刪隱藏所有目錄、詳情與新選擇，保留 bytes 及歷史組裝。同一有效 Admin grant 驗證，不受全站或隊伍唯讀影響。