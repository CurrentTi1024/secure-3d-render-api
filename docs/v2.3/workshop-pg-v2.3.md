# Workshop PostgreSQL V2.3 · 九表生产设计
2026-12-23 ｜ Image2CAD API V2.3（HTTP v1）｜ PostgreSQL 15+ / SQLAlchemy 2.x async + asyncpg / Alembic

**结论：保留 9 张业务表与现有 3 个 API/Worker 容器。** 不引入 MQ、额外服务、版本库或任务/文件重复表。此文定义生产实现与验收标准，不代表已完成官网、真实模型和目标 MinIO/K8s 联调。 初次上传/公共库建档的 post-review 修正已纳入同一未发布 V2.3 migration，不新增业务表；实际 PG16.16 11项测试通过。DDL 参考文件为 [workshop-schema-v2.3.sql](workshop-schema-v2.3.sql)。使用 Alembic 版本化进版，不得直接覆盖旧 projects 表。

## 1. 数据归属与 ERD

~~~mermaid
erDiagram
  TEAM_WORKSPACES ||--o{ GENERATION_JOBS : owns
  TEAM_WORKSPACES ||--o{ ASSETS : owns
  GENERATION_JOBS ||--o{ JOB_EXECUTE_LOG : retries
  JOB_EXECUTE_LOG o|--o| ASSETS : reserves
  ASSETS ||--o{ ASSET_WRITE_OPS : protects_overwrite
  COMMON_CONFIGS ||--o{ ROBOT_LIBRARY_ASSETS : vendor
  COMMON_CONFIGS ||--o{ ROBOT_LIBRARY_ASSETS : category
  TEAM_WORKSPACES {
    uuid id PK
    text official_team_id UK
    text_array member_nt
    bigint roster_revision
  }
  WORKSPACE_ROLE_GRANTS {
    uuid id PK
    text nt
    text role
    timestamptz revoked_at
  }
  GENERATION_JOBS {
    uuid id PK
    uuid workspace_id FK
    uuid request_id
    text request_fingerprint
    text input_state
    jsonb input_payload
    bigint upload_fence
    timestamptz upload_lease_until
  }
  JOB_EXECUTE_LOG {
    uuid id PK
    uuid job_id FK
    int attempt_no
    text state
    text provider_state
    text execute_fingerprint
    timestamptz admitted_at
    timestamptz released_at
    bigint fence
    timestamptz lease_until
  }
  JOB_RUNTIME_CONFIG {
    text scope PK
    int max_active
    int worker_max_active
    int max_starts
    int window_seconds
  }
  ASSETS {
    uuid id PK
    uuid workspace_id FK
    uuid attempt_id FK
    text kind
    text format
    text state
    text bucket
    text model_key
    jsonb file_manifest
    jsonb assembly_dependencies
    bigint revision
    bigint creation_fence
    jsonb retired_creations
  }
  ASSET_WRITE_OPS {
    uuid id PK
    uuid asset_id FK
    bigint previous_revision
    jsonb previous_manifest
    jsonb target_manifest
    text state
    bigint fence
    timestamptz gc_after
  }
  COMMON_CONFIGS {
    uuid id PK
    text config_group
    text config_key
    jsonb value_json
    bigint revision
    timestamptz deleted_at
  }
  ROBOT_LIBRARY_ASSETS {
    uuid id PK
    uuid vendor_id FK
    uuid category_id FK
    text bucket
    jsonb file_manifest
    text reference_url
    text creation_state
    bigint creation_fence
    timestamptz deleted_at
  }
~~~

| 表 | 含义与主要约束 |
|---|---|
| team_workspaces | official_team_id 全域唯一（用户已确认不增加 event namespace）；官网名单同步 revision 单调，member_nt 去重规范化，GIN 查询团队成员。 |
| workspace_role_grants | 官方可信 admin 角色同步及授予/撤销审计，不另设管理端角色赋权接口，不复制官网人员表；同 NT 仅一个有效授权。 |
| generation_jobs | 原业务 Job ID；workspace + actor + requestId 唯一；指纹固定；上传预留、upload_owner/fence/lease、明确 upload_failed、输入实际引用及过期。生成名称为 SINGLE- 加用户后缀，后缀 1–128，禁止路径字符。视觉任务 input_payload 仅五字段；文字任务 prompt 与选项。 |
| job_execute_log | 替代 job_attempts；attempt UUID 即模型 requestId，attempt_no递增，partial unique 一 Job 至多一个活跃 attempt；状态、最后确认 provider_state、独立 observed_state/time、真实错误信息、canonical execute_fingerprint、lease/fence、admitted/released/sent/finished 时间。Retry 客户端幂等 scope 为 workspace+actor+operation+requestId，原执行号及 accepted_snapshot（immutable JobResult queued）始终可恢复；检查 job、expectedAttemptNo、指纹一致。 |
| job_runtime_config | global、image_video、text 三行；max_active、worker_max_active、max_starts、window_seconds、lease_seconds、heartbeat_seconds、poll_seconds、revision、actor/update time；低配额不杀已有任务。 |
| assets | AI staging 与 attempt 一对一且复合 workspace FK；upload/assembly 无 attempt，但首次建档有独立 creation_owner/fence/lease/prefix、retry expiry、retired_creations 与 GC due 记录。同一模型保留稳定 assetId、当前 bucket/model_key/preview_keys/file_manifest、native URDF/依赖/derived GLB/interaction proxy 清单、scale_xyz、joint_preset、dimensions；revision仅CAS，不是历史。审核保留 decision_request_id/actor/fingerprint/name/time，后来编辑改名无损第一次决定重放。软删同时写 actor。 |
| asset_write_ops | 同资产至多一个 active op，幂等请求指纹、前一 revision/manifest/deps/metadata、候选集合、进度、租约、GC 时间；仅用于原子覆盖和故障恢复，旧清单不是用户版本库。 |
| common_configs | config_group + config_key 唯一；所有通用配置群组可 CRUD，vendor/category有 displayName，稳定 ASCII slug，revision/audit/软删除。 |
| robot_library_assets | 公共资产独立，vendor/category复合外键防止错类型；creation_state staging/ready/failed、上传租约/fence/退休候选、非ready不可见；多文件/六图验证、外部参考链接、创建/修改/删除 actor/time。停用字典不能用于新上传。 |

完整列及索引详见 DDL。CHECK 强制类型/长度/格式/形状、唯一性与部分状态不变量；跨行状态、访问权、文件真实内容、路径归属、配置激活、依赖引用由短事务及应用层强制。真实模型 SHA/尺寸不能用 PG CHECK 替代验证。
JSONB file_manifest 七个必要角色 model/front/back/left/right/top/bottom；每项 {key,bytes,sha256,contentType,etag}，etag 为平台读回存储条件写入验证值，不是 provider API 必填。真实 SHA 不能以 ETag 代替。附加清单 DDL 限制合计≤1024对象、单件≤32MiB、总≤1GiB、实际 MIME/摘要字段形状，且所有键不能重复或冲突七主件；业务路径/引用/实际文件仍需验证。键必须不同；对称模型的真实图像哈希可相同。extra_files 与 assembly_dependencies 为有界结构化文件清单，应用校验独立对象键、真实 MIME/bytes/SHA、路径归属、禁止与七主文件冲突或重复；Native URDF 可 standalone，依赖、派生 GLB、proxy 同一集合。Image2CAD AI 必须恰好七件、GLB 自包含可解析；Text2CAD URDF 输出另行正式契约。尺寸32MiB 模型、单PNG8MiB 初始限制按 V2.2，20–40MiB 等提升须同步迁移约束、上传/Render/网关和性能验收。

## 2. 身份与队伍隔离
- 官网为真实 NT/名单/默认队伍权威；JWT/授权校验交给可信的官网接口或验证适配器。Browser 提供 X-Workspace-Id 只选择权限范围，不能证明身份；默认自己队伍，多队无默认时必须选择，不猜。已验证的官方 Admin 可显式选择任一有效队伍执行读写，并记录真实 Admin NT 与目标队伍；提交前重查有效名单与官方身份。观察角色表仅防撤权竞态，不可独立授权。复赛报名仍需本人官网队员身份，不能代报。
- 名单按 globally unique official_team_id 同步；更高 revision 替换全名单，低 revision 拒绝；相同 revision 同内容幂等、异内容冲突。停用/移除成员使下一授权失效。长读取返回前复核成员及 scope，防止撤销后的响应泄漏。
- 所有 private SQL 以 workspace_id 限定；资产/attempt 的复合 FK 避免跨队引用；ID 无权同样不返回对象。MinIO 前缀不是授权依据，浏览器不能得到私有 key、原模型、长期可读签名 URL。
- Image2CAD A（分割6口）和 B（内网执行/回执2口）按既定无 Token 通道，由网关和内网精确隔离；C（工作台任务6口）校验 Bearer。其他 Workshop 业务路由也必须官网授权；API→Render 的内部认证并非 A/B。不改变既定 HTTP 200 code/message/data 与 Axios error/warning。
- 运行 DB 角色最小 CRUD，独立迁移账号 DDL；不开放公网。业务日志只记录必要 ID/状态/耗时/资源/actor，不打印 Token、媒体、私有 URL、选区数据。

## 3. Job 状态与数据协议

~~~mermaid
stateDiagram-v2
    [*] --> uploading
    uploading --> upload_failed: 前置校验/上传失败
    upload_failed --> uploading: 同 requestId + fingerprint 完整重传
    uploading --> queued: 验收输入+执行1+资产 同事务
    [*] --> queued: Text2CAD
    queued --> running: admission
    running --> pending_review: 七件完成且验证
    running --> failed: 权威终态/确定交付失败
    failed --> queued: 同Job新attempt
    pending_review --> saved
    pending_review --> discarded
~~~

无执行 attemptNo=0、input_state=uploading/upload_failed；最新 queued→queued；submitting/running/reconciling/verifying→running；failed→failed；succeeded 按当前 attempt 绑定资产的 pending_review/saved/discarded 映射。清理 input_state=deleting/deleted 不改变业务结果。后续资产改名/软删不重写原始决定，删除后不能拿任务预览绕过权限。

### 3.1 输入幂等、上传恢复
1. 浏览器 multipart 元数据先于文件：requestId UUIDv4、source、name后缀、mediaSha256、selection、真实 File。服务端计算规范摘要 SHA256(operation/workspace/actor/source/name/declared media SHA/完整 selection 规范摘要)，同 UUID 同内容幂等，异内容409；实际流式 bytes SHA、实际 EXIF/解码尺寸、视频 frameCount/PTS/16帧号互异且 mask 非空校验后才接受。仅五字段 input引用、SHA 存 PG；前置 uploading 保留规范请求指纹，无 Base64/videoId、无虚拟 attempt。
2. 短事务创建预留 uploading，owner UUID、fence=1、lease_until；重传在同 Job row lock 下递增 fence、分配新 owner/独立 staging 前缀，仅当前权威持有者回写；并行同指纹等待/返当前状态，异指纹拒绝。updated_at 不作为 fencing。上传失败/中断/过期，当前 owner 或合法接管者置 upload_failed 并清 lease，保留错误；同 UUID 完整重传而不是 retry 接口。接管前后对象前缀各不相同，迟到旧 writer 永不能写新 owner key；过期 staging 对象只按确认未引用前缀清理。
3. 外部 I/O 不持长事务；上传真实对象、验证 SHA/bytes/内容后，锁 Job CAS owner/fence/未过期/expected state，原子写 ready/five-field Input、attempt 1、唯一 staging asset/output keys，提交后才可离页面。响应丢失原 requestId 复查，不要生成新的 job。Text2CAD无文件直接一事务入队；上游独立合同。
4. 上游上传请求预算：图片20MiB、视频200,000,000 bytes、multipart≤250,000,000 bytes，输入实际解码资源另有限额。每 Pod 设共享 upload/spool 并发限制、磁盘 quota 与请求超时；不能用多个无界缓冲。API /tmp 原128MiB emptyDir不足一大请求：至少按 U×(最大multipart+受控解码临时预算)+安全余量配置 ephemeral-storage request/limit 与 emptyDir sizeLimit；初步 U=2、每活跃上传最大250MB落盘+额外250MB有界工作区，>1GB 加25%余量，示例2GiB而非已测值。若流式直接 MinIO 仍要测 SDK/框架实际 spool。达到容量立即退避/业务503，垃圾回收不能删已引用对象。

### 3.2 Worker、准入与 provider 回执

~~~mermaid
stateDiagram-v2
    [*] --> queued
    queued --> submitting: 原子准入、lease
    submitting --> running: accepted/running
    submitting --> reconciling: unknown/transport
    running --> reconciling: 无法确认
    reconciling --> running: 确认运行或delivering
    running --> running: delivering 释放计算槽
    submitting --> verifying: 首次确认succeeded
    running --> verifying: succeeded
    reconciling --> verifying: succeeded
    verifying --> succeeded: 七件已核验
    submitting --> failed: 权威失败或确定未发送
    running --> failed: 权威失败
    reconciling --> failed: 权威失败
    verifying --> failed: 确定不可恢复文件错误
~~~

provider_state 只记录最后确认 accepted/running/delivering/succeeded/failed；unknown 或 transport_error 只更新观察字段和下一查询时间，不能覆盖已确认状态。accepted→running→delivering→terminal，失败可在此前任一态权威结束；轮询可跳过中间态，不得倒退或 terminal 再写。lease过期不等于 provider 停机。
- 新 admission 才占 slot；**确认 delivering / succeeded / failed 任一即可首次填 released_at**（首次观察 terminal 同样释放），重复回执无副作用。对账/交付/审核不应继续占 GPU，但 unknown 保留此前释放事实，未释放则不释放。确知 pre-send 未发送的本地错误可终止并释放，仍保留 admitted_at 计数；正常尚未发送可恢复原 admission。
- 新提交在 PG 短事务内记录 admission、attempt UUID、不可变 canonical execute fingerprint（覆盖完整 input/output/UUID），外部 HTTP 前另事务记录 sent_at 发送意图；之后 crash/ACK丢失必先查同 UUID receipt。只有 provider 真实验证“持久且跨副本原子幂等绑定 UUID＋摘要、记录保留长于最大对账期、重放不启动第二次 GPU”时，才允许有限同 UUID 原请求重放（默认关闭）；否则 unknown 隔离并人工权威对账，不释放、不换 UUID 重送。此为 PROD 硬门槛。
- Worker lease_owner 随机进程 UUID、fence 单调加，PG server clock；每次回执写入、heartbeat、recovery 都校验 attempt/owner/fence/未过期/状态，CAS affected row=1。外部 connector I/O 不持 PG 锁；超时或旧回执对当前、新 attempt 无效。接管 expired submitting/running/reconciling/verifying 只续对账，不重复 admission。
- provider succeeded 后实际获取七件指定对象（七个 key 精确匹配、互异且不同 input keys），readback 校验 SHA、长度、MIME、GLB 2.0 自包含实际解析、PNG 六图真实解码、视角约定经非对称样本标定。Provider 不调用 Render 代生成视图。临时读取失败在 verifying 中重试，确认权威终态且不可恢复才失败；delivering 缺件由模型端补交付，不重新跑计算。
- 短事务锁 Job→当前 attempt→asset 验 fence，执行 succeeded/finished_at、资产 pending_review/file_manifest 同时 commit，写入 input_expires_at。故障 attempt staging asset 置 discarded且无用户决定，迟到文件不进入新资产。保持原 Job、新 attempt UUID/编号/new asset ID/new keys。
- Retry 先查询 workspace+actor+retry requestId 指纹及原 attemptNo，再锁 Job/current attempt，核 expectedAttemptNo、已确认 failed、输入 ready/期限/权限；外部核验真实对象可先做，短事务重新确认 state/reference/expiry 未变后原子新建 attempt+staging asset。清理与 retry 同一 Job row lock：无活跃 attempt 才置 deleting，提交后精确幂等删 input，最后 deleted；若清理先获锁，retry 410；成功输入可即时回收，失败初始留24h，unknown/queued/在途禁止删；文本文案按保留策略。
- Decide 先查 workspace+actor+decision requestID，校验指纹（含 job/attempt/action/name）；锁 Job→当前 attempt→asset pending_review，记录 accepted decision state、name、actor、request UUID、fingerprint，返回原资产ID及不可变决定名。只允许原 actor+同 UUID+同指纹重放，即使后来资产改名/软删也返回原接受结果；任何不同 requestId（即使同动作/同名）或反向/异内容/过时409并刷新。仅保存或废弃，不自动重跑。
- Preview 读当前 attempt 对应已验证资产，权限/非删除检查；短事务 pin 当前 manifest 与 revision，按其精确 immutable PNG 读取；返回前再次验证 workspace、授权、删除状态及必要 revision/read gate，不暴露已撤销对象；版本变更409/刷新。

### 3.3 PG 多副本准入（无新表）
默认配置均为拟定初始值，实测后热调：
| scope | max_active | worker_max_active | max_starts | window_seconds |
|---|---:|---:|---:|---:|
| global | 4 | 2 | 2 | 60 |
| image_video | 2 | 2 | 2 | 60 |
| text | 2 | 2 | 2 | 60 |

固定锁序 global config→source config→Job→attempt→asset→write op；其他事务不反向获取 config。READ COMMITTED 单独下一条 SQL 统计（避免等待 config 锁时旧快照）。global/source active=admitted_at IS NOT NULL AND released_at IS NULL；global/source starts=admitted_at在 DB clock 滑窗；per-worker active 按 admission_worker 记录发起进程。本地 semaphore 使用 global worker_max_active + source cap，receipt I/O另有有界并发，不会因为 GPU 槽满使查询死锁。进程重启新随机ID，留下的 in-flight 仍算global/source，不能清掉。
~~~sql
BEGIN ISOLATION LEVEL READ COMMITTED;
SELECT * FROM workshop.job_runtime_config WHERE scope='global' FOR UPDATE;
SELECT * FROM workshop.job_runtime_config WHERE scope=:scope FOR UPDATE;
-- 另起 SQL 统计 global/source/worker active 与 starts；限额为0暂停新增；
-- 已承诺 admission 继续收尾；若所有条件通过，选择 Job 先于 attempt。
SELECT j.id FROM workshop.generation_jobs j
WHERE j.input_state='ready' AND j.source_type=ANY(:source_types)
AND EXISTS (SELECT 1 FROM workshop.job_execute_log e
 WHERE e.job_id=j.id AND e.workspace_id=j.workspace_id
 AND e.state='queued' AND e.due_at<=clock_timestamp())
ORDER BY j.created_at,j.id LIMIT 1 FOR UPDATE OF j SKIP LOCKED;
-- 锁 Job 对应 queued attempt，重查条件；UPDATE submitting/lease/fence/admission_worker/admitted_at。
COMMIT;
-- 持久 sent_at/execute_fingerprint 后才发 HTTP
~~~
配置更新也遵循锁序、revision CAS，降低限额不主动取消已有执行；默认 lease240s、heartbeat30s、poll30s；每次释放一个计算槽主动补位，空闲有界 poll+jitter，PG LISTEN/NOTIFY可选非必要。新 admission 和已 admitted 执行对账两条路径分开；后者不受启动限流。任务中心有活动任务时每60s，详情5s，离页/不可见/请求在途降频/暂停，只查 PG 不调用AI。
指标：每 scope active/window starts、queued/max wait、unknown age、lease reclaim、provider compute/交付时间、pool/锁等待；unknown 超阈值告警但不释放。Render 为已有同步HTTP服务，资源与并发在 Render 部署控制，不纳入 job_runtime_config。

## 4. MinIO 存储与用户同资产覆盖
路径使用 globally unique teamId，**不增加 eventId**；日期按首次分配业务时区固定。所有路径由平台生成，ASCII，原始显示名不构造对象键。
~~~
bucket
└─ robotic_workshop/
   ├─ 3d_workbench/{official_team_id}/{YYYY}/{MM}/{DD}/
   │  ├─ jobs/{jobId}/input/{fence}-{owner}/source.ext
   │  │                                     selection.json
   │  └─ assets/{assetId}/
   │     ├─ model.glb | model.urdf | robot.zip | robot.7z | assembly.json
   │     ├─ previews/{front,back,left,right,top,bottom}.png
   │     ├─ create/{positiveFence}/{model,previews,dependencies,geometry…}
   │     └─ candidate/{opId}/{model,previews,dependencies,geometry…}
   └─ robot_library/{vendorSlug}/{categorySlug}/{assetId}/...
~~~
PG 存完整 bucket/key；旧实际 key 保留不按新规则重推。七个首次输出 key 可预留，不对浏览器暴露。每个 attempt独占 assetId；模型只读指定 input、只写指定 output，conditional put 如果文件既存必须实测 SHA/长度一致，不可覆盖其他 attempt、更不能访问整个队伍目录。所有上传检查真实格式、archive traversal/zip bomb、内部URDF URI、依赖完整性及资源限制，不信扩展名。

### 4.1 不保留版本：同 assetId + 原子 current-manifest swap
~~~mermaid
sequenceDiagram
 participant U as User
 participant A as API
 participant P as PG
 participant M as MinIO
 U->>A: Edit save + expectedRevision + requestId
 A->>P: Lock asset, reserve active op
 A->>M: Write unique immutable candidate file set
 A->>M: Verify files + all dependencies
 A->>P: CAS revision, all metadata and manifest, op.done
 A-->>U: Same assetId, directly replaced current content
 A->>P: Retired keys eligible after grace
 A->>M: Delete only unreachable old objects
~~~
1. 用户保存 GLB/URDF/组装改动，锁已保存资产；校验 owner/expectedRevision/请求指纹，同资产至多一 active op。asset_write_ops 保留上一 manifest/extra_files/assembly_dependencies/metadata 及目标 plan；以 opUUID 唯一 candidate prefix 条件写入。真实模型文件、native URDF/archive/引用 mesh、derived GLB/proxy、六图、scale_xyz/dimensions/joint_preset、assembly.json及其依赖等作为一个逻辑集合，不泄漏半成品。候选键唯一永不重新激活。外部 I/O 不持事务。
2. 完整校验后短事务 asset→op lock、revision/owner/fence/权限/未删检查，原子切全部 model_key/preview_keys/file_manifest/extra_files/assembly_dependencies/metadata、revision+1，op.done 与 GC deadline 同时提交；响应丢失按同 requestId 返回。旧 writer 只可能写自己的 candidate prefix，无法修改新当前内容。失败则旧 manifest 保持当前；新 owner 可重建同一候选，未知时 needs_reconcile，不能随意宣告完成。软删除和编辑、发布互斥于同 asset row。
3. 读取在 PG 一致快照 pin manifest/revision，不混读前后集合；流式校验字节/SHA 后返回，必要时返回前校验 revision 与仍授权/未删。每个使用 pinned keys 的读/Render/复制均有**实际硬 deadline**（初始180s，须实测），不允许过期请求继续读。旧集合最短 grace ≥最长实际 read deadline+时钟/取消余量（初步10min）；若长任务要额外时间必须采用自己拥有的快照或显式延长统一 grace 配置。只读保护下的 immutable sets 使 GC 不会碰仍使用的对象。
4. GC 按资产锁和 op 状态检查 old/candidate set 不是任何当前 manifest/自有依赖，gc_after 到期后精确按 key 删除，不盲目 prefix 删除或桶 TTL。旧键永不重新发布，避免 check-delete race；当前 active asset 软删除仍保留对象。晚到未发布 PUT 只能生成孤儿，定期按 op 清单/宽限清理。记录 gc_done_at；回收旧物理内容与详细清单后留最小审计/幂等结果（按批准保留期限），不提供历史版本或恢复接口。若需要持久独立已保存组装，不共享源库的旧 key（见下一节）。
5. 强迫 7 个物理固定 object key 原地覆盖无法靠 ETag 保证多对象原子性、ABA/迟到写 fencing；本生产方案在逻辑稳定 assetId + 同一目录约束内直接替换当前内容，**物理 key 可以改变，用户没有版本历史**。不需要额外版本表。禁止将失败的固定键方案冒充已实现的强原子保存。

### 4.2 组装保存独立快照
保存 assembly.json 中有实例、空间/关节变换、连接关系、来源及自有 virtual object ID。每个独立几何文件/URDF完整依赖包按已授权的 pinned manifest，复制到该 assembly 自己的不可变 geometry 集合（同一 SHA 在同 assembly 内一次复制）；assembly_dependencies 保存精确 keys+内容摘要、大小、类型和归属。新一轮组装保存候选内重新验引用、七主件、依赖及元数据，同事务切换。源模型后来覆盖/软删或 Robot Library 停用，不改变已经保存组装的几何/关节／尺度。禁止旧 assembly 引用别队私有 key；无 assembly_items 表。已有旧 published/snapshot 若迁移，只有实际验证官网官方参赛标识才保留 published_ref/不可编辑标记，不新增“官方提交”写逻辑；报名入口仍官网交还。成本与总组装文件预算需实际验证。

### 4.3 首次导入、首次组装与公共库上传（post-review 修正）
首次建档不同于已有资产编辑覆盖。防止 MinIO 已 PUT 但 PG 记录尚不存在造成无人对账的孤儿，**先持久化 staging 预留，再做任何对象写入**（本地解析、真实上传 SHA 与渲染验证可先做；禁止以未进 PG 的 MinIO marker 代替 reservation）。无需第十表。
- 使用确定性稳定 assetId（workspace/actor/requestId 与 operation 作用域或 admin/stock namespace），同请求摘要固定；短事务锁定/预留 row，creation_owner 为随机 UUID、creation_fence 从1递增、creation_prefix 以稳定 assetId 下 /create/{positiveFence} 命名，必须是独立不可变目录。lease初始15min，creation_expires_at 初始24h（retry窗口），每次 lease 必须不晚于 retry expiry。上传权限、厂商/类别与可用性仍须服务端核验。
- 非 AI assets 用已有 state='staging'，此时 file_manifest=NULL，必须有 requestId/fingerprint、有效 owner/lease/prefix、fence>0、expiry；AI staging仍由 attempt fence/七件输出所有权管理。robot_library_assets 用 creation_state='staging'，file_manifest=NULL 且 visible=false；ready 恰好要求真实七件完整 manifest，普通用户仅查询 ready+visible+deleted_at IS NULL。失败/未验证资源禁止预览/发布。
- 上传 I/O 在 DB 事务外；所有写入只能使用本 fence prefix，模型/六视角/附属依赖准确条件创建。候选全部 readback 验证完成、权限及必要厂商分类仍活动后，短事务原子核对 row 的 request digest + creation_owner/fence/未过期 lease + staging 状态及准确分配键，切换 saved 或 stock.ready、完整 manifest 和元数据，清 owner/lease/active prefix及失败错误，同一稳定assetId不变。Stock ready 初始仍未发布；显式 admin publish 后才 visible=true。
- 同 ID/digest 若已有有效持有者不允许并发新写；若已完成，返回同一 accepted asset ID；异摘要 409。失败或过期租约可在 creation_expires_at 前同 ID 同 digest 接管：一次 row lock 内把旧 active prefix 放入 retired_creations，创建新 owner/fence/独立 keys，绝不重用旧 fence。超过 expiry 返回410、要求显式新请求。非 AI assets 初建失败用 discarded+NULL manifest+英文错误，stock用 creation_state='failed'。旧 owner 的任何晚到提交 CAS 失败；晚到 PUT 只能写已退休目录，不能污染当前。
- retired_creations JSONB 存最多16个记录 {prefix,retiredAt}；每个必须是本 assetId 的已分配 numeric fence、唯一、非当前 active prefix、安全 ASCII 路径、UTC timestamp；creation_cleanup_after 与非空退休队列同时存在。满16先完成有界 GC，拒绝再加未经清理的候选。失效 staging 行由后台有界 sweep 在 row lock 下转 failed/discarded、append exact retired prefix、清 active ownership；不自动发布、不自动放开不同摘要。
- GC 处理 retired prefix 前重新锁 row 确认该 descriptor 仍在、不是 active reservation，也不属于该资产或任何其他已验证当前 manifest/自有依赖；仅列出该确定性私有 prefix+"/" 子树，不盲扫/删团队或整个资产根路径。等硬读写期限和部署测定余量（初始至少1小时），真实 list/delete/readback确认无剩余；两 worker 处理同退休目录亦须幂等，最后短事务 recheck 并移除 descriptor/更新下一 GC due（为空置NULL）。不可只把 PG 标记 removed 认为对象已删；错误保留描述、退避和告警。若目标对象存储无法证明迟到写超过请求硬期限的界限，延迟或保留对账，不将该环境视为生产已过关。必要后台定期以固定预算复查已过期目录，解决后到孤儿，不重用任何旧 key。
- 这不是资产版本表：退休集合仅是尚未可见/待回收的初次候选，既不出现在资产列表，也无历史恢复 API。已有已保存资产的覆盖仍使用 4.1 的 asset_write_ops，不改变 current-manifest 方案。
- 相关约束：valid_creation_path 约束 owner 当前 model/六图均在本资产且本 fence 的精确 prefix 下；valid_retired_creations 禁止其他 asset、未来 fence、重复和当前 prefix。SQLAlchemy/PG 条件更新影响行数须1；DB约束不代替真实存储验证及清理。

### 4.4 Robot Library 与 common_configs
管理员上传公共资产独立路径，先校验文件及六视图真实内容、关联合法厂商/类别，最后短事务写 row，visible=false；只有明确 admin publish、再次核验完整性后设为 true；unlist 设 false，不删除文件；普通使用者仅查询 visible=true且deleted_at为空，admin可查未发布项。远程单选/搜索/新增/CRUD通用字典按 config_group/keyword 分页；vendor/category displayName、可选合法产品URL；slug稳定不可修改，重名若已软删则明确恢复或冲突，不 silently 新建。配置修改 revision CAS、审计 actor/time；停用不破坏现有 FK，但上传锁 config 行并验证活动状态，避免新增引用已停用项。分类/厂商联动及分页后端查询，不下载全库。外部链接供用户点击；服务端禁止无控抓取。common_configs 池并非任意前端配置可读取秘密或绕过授权。运行配置、通用字典、Robot Library审改及使用者资产 rename/delete 等短元数据操作采用 expectedRevision CAS + 单行最新成功请求 receipt（last_request/last_mutation ID、actor、fingerprint、bounded result JSON）。仅同一最新请求可复原返回；更早请求的旧revision必冲突409并刷新，不宣称保留无限历史幂等。创建类持久 requestId/fingerprint 独立；生成retry/decision则按永久原始快照及幂等键规则。

## 5. 查询、连接与运维
- task/list base set 按 workspace、keyword 字面 substring（转义 %/_）、source（image_video合并筛选，返回真实 image/video/text）构建；LATERAL/latest attempt，LEFT JOIN 当前资产计算 phase；8类 summary忽略 phase，total/items 再筛 phase。单 SQL CTE或同一 REPEATABLE READ 只读短事务稳定快照；排序 created_at DESC,id DESC；pageSize 9/18/36。
- canRetry依据 PG 权威失败与 input ready/有效期/权限且无 active execution，列表不 N+1 调 MinIO/provider；真正 retry重新核验。progress未知省略，不伪造百分比。业务409状态冲突、410输入过期、422校验、403/404越权、503暂不可用；HTTP非200由Axios error，不暴露 SQL/堆栈。
- 索引涵盖 workspace 排序与source、due/活跃/starts、cleanup、软删除资产和库 facets/配置；75队初始不引入分区/缓存/搜索服务，实际 EXPLAIN ANALYZE 后再扩。应用的跨表锁/条件更新必须以实际 PG 竞争测试确认。
- SQLAlchemy 2.x AsyncEngine+asyncpg，每请求/任务短事务独立 session，不在外部HTTP期间持连接或锁。pool_pre_ping、pool_timeout初值5s、statement_timeout15s、idle_in_transaction_session_timeout30s、lock_timeout2s、pool recycle按基础设施设置；有限幂等事务重试+jitter。DB/MinIO TLS和密钥通过部署Secret，日志不泄露。运行readiness核对Alembic head、连接、必要配置行；liveness只测进程可服务，不因上游模型/MinIO短失联反复重启。Worker restart在 lease接管及receipt对账上恢复。
- 4 Pod，每 Pod 3 容器（API、image worker、text worker），池按每进程：API pool_size=4/max_overflow=2；两个Worker各2/1；max连接4×(6+3+3)=48；滚更若1 surge=5×12=60，另计迁移/监控/平台余量，必须小于目标PG可分配 max_connections（不是只计算一个worker）。以实际连接峰值与等待指标调整；API和Worker/Render独立CPU/memory/ephemeral-storage资源设额，生成请求长但不等于 Worker 重计算。

## 6. 进版、回滚及生产验收
- Alembic 独立迁移 job（非四个副本 startup 竞争DDL）；创建隔离 workshop schema、纯校验函数、9表、索引/约束、默认配置，Alembic version表非业务表。全部 SQL schema-qualified；旧 projects 不删除。
- 已有 stage job_attempts 使用 rename＋add/backfill→验证约束，不能伪造 provider确认、输入/输出SHA、真实队伍与发布记录。旧 projects 的 opaque body 需 inventory/映射（队伍、任务、资产、草稿、组装、软删、已发布资料）；无可信归属/状态的数据先隔离，不默认分给某队。
- 阶段：固定三仓main→同一V2.3契约及迁移→隔离PG/MinIO/真实服务SDK→备份恢复演练→暂时停写/旧数据迁移核验数量、归属、hash、可解码性→灰度→明确切换。无长期双写；旧表留存到通过退役评估。
- Rollback：未接受新写时旧应用可直接回旧库；已有新写要先暂停、导出/验证逆迁移与对象清单，绝不能直接drop新表丢数据。运行中AI按同attempt对账，不重派；Alembic downgrade只在空库/已确认无业务数据时演练，生产非空拒绝 destructive downgrade。
- 校验清单：
| Gate | 验收内容 |
|---|---|
| DB | PG16 disposable schema/constraints、Alembic upgrade/downgrade空库、实际旧数据dry run、备份恢复。 |
| 多Pod | 4 Worker竞争、global/source/worker/starts限额、0与热调、lease接管、重复/乱序/unknown、首次终态/提前释放、不重复GPU执行。 |
| 上传与幂等 | 同/异指纹、进程中断各阶段、fence旧回写拒绝、真实SHA/PTS/mask、input cleanup-vs-retry、同job/决定重放。 |
| 发布与恢复 | 实际MinIO条件创建、七件缺失/乱序/不符、SHA/类型/解码、原子替换与在途读、晚到PUT隔离、GC及assembly独立快照。 |
| 安全 | 官网真实身份/成员撤销、队伍隔离、admin显式跨队读写、真实操作者审计、不代报、无token A/B内网边界、归属路径、archive bomb/非法依赖。 |
| API/界面 | 统一Axios envelope、8状态分页统计、上传0、主动补位、真实六视角、直接Render、不下发模型。 |
| 性能 | 真实service模型吞吐、K8s 4 Pod实际CPU/RAM/ephemeral-storage、PG pool/locks、RPS/P95/P99、最大输入输出、读期限与GC安全。 |

本次 design review 改进了旧V2的每worker限额缺失、provider回执不一致、上传timestamp CAS、七件校验、单文件覆盖风险、通用配置不足、团队路径/授权、状态查询字段及正式进版。最终 9 表不变，不宣称 real upstream/SSO/target MinIO/生产集群已通过；相关硬门槛必须跟实际实现与验证报告逐项闭环。


## 9. Post-review 追加验收 2026-12-23
本次修正冻结同一未发布 0002_workshop_v23 migration；未修改 PROD 已应用 revision，历史 stage 0002 通过后续追加 migration 保留原记录，不静默覆盖。文件 SHA256：5d6ab7a6a682c568661b67b46a45c6d28da0d860fd93aa9c34b61b78644da356（43 条冻结 SQL 语句，排除参考脚本 BEGIN/COMMIT）。
Windows Docker PostgreSQL16.16，以精确 SQLAlchemy2.0.59、asyncpg0.32.0、Alembic1.20.1 执行 tests/test_v23_schema_pg.py 共 11 项通过（16.94s），覆盖此前 migration/降版/完整字段限制及新首次建档：
- 没有 owner+fence 的非AI staging、错误 model prefix、超过 expiry 的 lease、未清 owner 的 saved 均拒绝。
- 过期候选退休、新 fence、新 keys，老 writer CAS affected rows=0；正确当前候选发布后仍保留退休描述。
- stock 未验收不得 visible/ready，缺少失败错误状态拒绝，完整已验收后方可显式 publish。
- retired prefix 跨资产、遍历、未来 fence、重复、当前 active prefix、超16与非法时间均拒绝。
上述证明 PG 结构与迁移有效；平台实际上传/MinIO 的断点I/O、对象删除、晚到PUT、权限与GC硬期限仍需真实集成测试，不能只以数据库测试承诺 PROD。


## 10. 历史 Phase-one 进版桥接与上线闸门
保留历史 0002_workshop_expand 的冻结文件原样（Git blob 3a525443fa7e6f45d76a29b917fc81d853752b6f）；0002_workshop_v23 的 Alembic parent 直接接历史 revision。此前已 stamp 且结构正确的 PG 旧库可正常 forward upgrade；fresh 进版也会建立历史 public Phase-one 八张表及 public.projects，作为非活动、只读的兼容保留层（含一条精确 bootstrap runtime 默认记录），**仍只有 workshop schema 九张活跃业务表**。不为减少表数改写已存在的 revision 或删除历史数据。历史无归属内容不能自动拷贝至 V2.3，更不猜测官网身份与模型映射。
上线前只读盘点 public.projects、public Phase-one 每表与 workshop 九表行数/结构、migration head。旧 Phase-one runtime 仅当完整原始 bootstrap 默认值且只有一行才不算业务数据；部分历史表或异常结构拒绝上线。如果任一旧业务表非空或配置被实质修改，API/Worker 仅允许部署方真实核验的 reconciliation report（挂载本地文件+精确SHA、reviewer/time、完整 checks、实际源和目标 baseline counts）。任意 64hex 值本身不能绕过；报告不是内容级验证的替代，必须真实完成官网映射、对象完整性、执行与审核、软删、组装引用、备份回滚以及停用/撤销旧写入。首次 CLI 严格比较源与目标统计；运行中源统计固定，目标基线之后正常增量允许、不允许低于已批准行数。旧记录等数量替换不能靠 count-only 盘点发现，所以必须停止旧写入并完成详细数据核对。报告不含私有实体值，错误/CLI仅输出必要计数，不泄露记录。详细配置见 deploy/v2.3/README.md。
最终 release head 0003_legacy_cutover_guard 新增一个固定、无调用参数的 SECURITY DEFINER 聚合盘点函数（不是业务表），撤销 PUBLIC EXECUTE；只向实际 API/Worker DB角色授予 EXECUTE 与 workshop USAGE，应用角色无需历史 public 表的 SELECT 或 DML。函数固定 search_path=pg_catalog、所有旧表全限定名且仅输出数量、存在性和默认配置布尔事实；迁移角色持有最小授权。旧 RC 单独 stamp 0002_workshop_v23 的库也可仅追加此函数。新 workshop schema 没业务数据且默认配置未修改时可安全降回历史 revision；不删除 public.projects 或 Phase-one 表/行。任何有新业务数据、修改运行配置或未知对象依赖的 downgrade 拒绝 destructive operation。

## Independent GLB surface-cut feature branch supplement
The original nine-table V2.3 schema above is unchanged as baseline. This independent branch adds only a short-lived surface_cut_intents table via Alembic 0004_surface_cut_intents (previous head 0003_legacy_cutover_guard). See [surface cut feature](surface-cut-feature-contract.md) for additive ERD, state/ownership, migration, cleanup and rollback details. Not a user-visible revision history and not enabled by default.
