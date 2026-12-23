# Image2CAD 开发接口规范 · V2.3
2026-12-23 ｜ HTTP API v1 ｜ 生产开发候选基线（尚未完成双方真实服务联调）

**结论：保留 V2.2 的服务划分与 14 个 POST 接口。** 本版冻结的是推荐请求/响应、状态转移、文件约束及失败恢复的开发契约，而不是已经通过真实生产集群测试的上线证明。各环境地址、模型的视角/角度能力和容量参数在联调验收后定版。OpenAPI JSON 与本文同时生成；示例为合成数据，不代表真实模型输出或内部地址。

## 1. 模块职责与公共规范

### 1.1 模块定位

Image2CAD 将用户选定的图片或视频目标重建为 GLB；在工作台通过六张正交 PNG 检查生成结果，满意才保存。图片、视频的交互分割与正式生成分开，关闭分割会话后仍能提交已确认的完整输入。Text2CAD 的**生成入口**独立定义，但任务查询、重试、审核为工作台的公共任务模块。

| 模块 | 负责方 | 关键交付 |
|---|---|---|
| 交互分割 | Image2CAD Service（模型团队） | 图片 mask；视频会话、追踪、16 帧自动选择 |
| 确认生成 | Workshop Backend | 队伍权限、完整输入验收、MinIO 暂存、PG Job/Attempt |
| 执行重建 | Image Worker ＋ Image2CAD | admission、幂等执行／回执、七个指定对象 |
| 结果审核 | Workshop Backend | 六视角 PNG、保存或废弃、团队资产可见性 |

**不新增 Image2CAD API、PG 表或独立容器。** 沿用此前 9 张 PG 表、3 个相关容器的设计约束（本章节非整个网站的部署清单）。工作台 Deployment 初始 4 Pod 副本，每个 Pod 固定三个相关容器：Workshop API、Image/Video Worker、Text Worker；独立进程，共用 PG。Image2CAD、Text2CAD 模型与 Render 是已存在的外部服务，不计入工作台三个容器。已有 Render 服务专供用户实际编辑操作，不替代 AI 交付六视角；不让生成 Worker 调用 Render。持久层采用 V2.3 九表设计（Job 与 job_execute_log 分离，attemptNo=0 由真实无执行记录映射）。使用 SQLAlchemy async + asyncpg、Alembic 迁移；不伪造 attempt=1 绕过数据库约束。运行时配额与队伍权限由 PG 持久控制，Render 独立同步请求，不使用 AI job 配额。

### 1.2 HTTP、路径与调用通道

**业务接口全部 POST，禁止 GET。** 路径沿用此份 V2.1 已约定的 `/api/v1/{module}/{function}`，不在本次改接口前缀；URL 不拼业务 ID 或查询参数。Origin 不含路径，Base URL=Origin+ `/api/v1`，不可重复拼接。文档 V2.3 是契约修订号，URL v1 不变；V2.1 到 V2.3 含 breaking changes，前后端及模型服务须同步切换。V2.3 仅增补 image_video 筛选规则并收紧原有语义，不改变端点数量；不得假设旧版本可混用。

| 通道 | 调用关系 | 认证与网络边界 |
|---|---|---|
| A（6 个） | 浏览器 → 官网同源网关 → Image2CAD 交互接口 | 暂不校验 Authorization；不转发工作台 Token |
| B（2 个） | Image Worker → Image2CAD 重建与回执 | 暂不要求服务 Token；仅内网精确路由，浏览器不可访问 |
| C（6 个） | 浏览器 → 官网同源网关 → Workshop Backend | 必填 Authorization: Bearer <token>；由可信身份解析真实操作者及队伍 |

开发、测试、生产分别配置 HTTPS Origin、MinIO bucket 与服务部署配置；B 使用独立配置 IMAGE_CAD_URL，仅 Worker workload 经私网 NetworkPolicy/ACL 调用，示例地址均为占位；无浏览器路由。只有 C 带工作台 Token；不引入额外 Cookie、X-Workshop、service token。可选 X-Workspace-Id 只选择授权范围，省略使用认证主体的唯一或官网权威默认队伍；无唯一默认时返回业务 422 并要求明确选择，传入无权队伍禁止 fallback。经官网验证的 Admin 可指定有效目标队伍跨队读取、保存和生成；真实 Admin NT 保留，不得代替成员。复赛报名仅可由本人以真实队伍成员身份操作，禁止 Admin 跨队代报。A 无 token 不代表公开互联网：仅经官网可信网关会话/ACL 或受控私网进入（不转发 Bearer）；同源不是身份校验。精确白名单路径，无匿名计算入口/公网重建入口、按可信访问者及 IP/会话设请求大小、速率、并发与计算配额；videoId 是至少 128-bit CSPRNG 随机能力标识，不能猜测/日志泄露，禁止缓存。网关校验可信来源及精确路由、拒绝跨域预检放行；Origin 不是客户端身份或可替代限流的信号。上传会话能力仅通过请求体返回，不放 URL/日志；官网网关可以独立验证官网会话 Cookie/ACL；不向 A 转发 Cookie 或 Bearer，A 及 Workshop API 本身不得用 Cookie 替代本契约身份校验，所有 A 响应 no-store。在模型接口无需应用鉴权的约束下，必须有受控网络入口、计算额度与 DoS 验收；若网关无法提供上述边界，生产发布禁止开放。本版不偷偷新增鉴权头。

### 1.3 序列化／幂等／传输

- JSON UTF-8、lowerCamelCase、大小写敏感，拒绝未声明字段、错误类型、重复 JSON key、超长值和 NaN/Infinity。JSON 语法损坏属于 HTTP 400，格式正确但业务字段不合法属于 HTTP 200 code=422；同权限域幂等冲突和状态冲突均为 HTTP 200 code=409。可选字段无值省略，只有失败 envelope 的 data 固定 null。时间 UTC RFC3339（Z）。
- multipart/form-data 的 file 传真实二进制，不是路径字符串；points/selection 为 `application/json` 分段，元数据先于 file 以便发现错误时停止写。浏览器 FormData 自动生成 boundary，不手工设置。示例 @filename 仅表示文件分段。本地模型例使用 uuidv4 幂等 ID；执行编号也是平台生成的 uuidv4，查询沿用。
- 同一操作的 requestId 保持不变，真正新操作换值；不同内容同 ID 返回 HTTP 200 + 业务 code=409，不允许偷偷换号重投。名称先 trim/NFC，再检查非空、长度与系统前缀；存储键从不采用名称。A 的状态修改在 videoId/操作范围内去重，首次 upload 按随机 UUID 和实际媒体 SHA 去重，并限缓存期限；相同 UUID 不同字节不得返回已存在 videoId。B 按执行 requestId 及规范请求摘要去重；C 按 verified workspace + actor + operation + requestId。重试判断须先查原幂等结果再检查最新状态，避免合法重放被错误拒绝。
- 文件不按扩展名判断，校验真实解码、格式与大小；服务端及网关流式计数，超限立即拒绝并回收临时对象，不能只信 Content-Length。禁止跨请求共享解码缓冲无上限增长，所有服务设置连接、读取、整体处理时限。

### 1.4 统一响应、HTTP 和前端 Axios

除 job/preview 的成功 PNG 外，业务处理成功或失败一律 HTTP 200 application/json，只有 code、message、data 三个顶层字段。成功 code=0、message="Success"、data=规定对象；非零失败 code、英文 message、data=null。查询失败任务本身可成功，code=0、data.phase=failed。不可将 HTTP 200 理解为生成成功。

| 层级 | 值 | 含义/前端动作 |
|---|---|---|
| HTTP 非 200 | 400/401/404/405/413/415/429/500/502/503/504 | Axios error 原始 message 统一 error toast；401 走登录流程，429 退避 |
| 业务 403/404 | 权限或不可见 | warning 后停止读取；敏感对象可统一 not found |
| 业务 409 | 版本/状态/幂等冲突 | warning，刷新详情，不用新 requestId 自动重试 |
| 业务 410 | 会话或原输入已过期 | 退出不可恢复阶段或重新选择素材 |
| 业务 422 | 参数、输入、模型、Mask 无效 | 修正后发起合适的新操作 |
| 业务 429/503 | 暂不可用 | 退避，幂等操作相同 requestId |

Axios 拦截器：HTTP 非 200 → error，优先使用安全可显示的 HTTP response.message，否则 Axios error.message；HTTP 200 JSON code != 0 → warning，展示后端英文 message，不二次翻译；code=0 → 解包 data。业务 403/404 不揭露对象是否存在，统一授权 scope 内查询。所有 A/B/C 响应 no-store；禁止 HTML、未知 MIME 或 200 非法 envelope 当作成功。preview 请求 responseType=blob，若 Content-Type=application/json 先解 Blob 再走同一规则，不能把错误 JSON 当 PNG。成功 PNG 加 Cache-Control: private, no-store、nosniff；创建/替换 Blob URL 后释放旧对象。禁止曝光原模型 Key、签名 URL 或私有凭证。业务日志仅输出 requestId、jobId、状态、时延/大小及错误码，不输出 Token、模型、点集或原片。

### 1.5 初始资源与超时预算

以下是**拟定的可执行初始预算**，发布时与模型部署环境、Render 接收上限、网关实测共同确认；不是已测吞吐承诺。二进制字节上限按未压缩请求/响应计，避免 gzip 绕过。

| 对象 | 初始上限/行为 |
|---|---|
| 图片 | JPEG/PNG，20 MiB；校正后宽、高各≤8192，总像素≤16,777,216 |
| 视频 | MP4/WebM，200,000,000 bytes；拒绝不可解码、实际帧无稳定尺寸/单调时间轴；初始最多 18,000 显示帧、总时长≤180s、所有帧累计解码面积≤12,000,000,000 像素（稳定尺寸 width×height×实际帧数）；upload 元数据 JSON 总量≤1 MiB；可按环境下调。逐帧预算、墙钟超时与同步解码并发/内存上限独立设置，任何上限触达即终止；禁止把所有帧解码到 heap |
| 单 Mask | 原尺寸 8-bit 灰度 PNG，解码 PNG 文件≤2 MiB；标准 Base64 最大 2,796,204 chars |
| 视频传播 | 16 个 selected，JSON 响应≤48 MiB；无法满足时业务 422，不能默默只返回部分 |
| 批量 Mask | 最多30帧且响应 JSON≤8 MiB；可提前截止，由 nextStart 推进 |
| job/create multipart | 整体≤250,000,000 bytes；先验元数据、后流式接收 file，禁止堆积到 Python heap。初始 API 每 Pod 同时最多2个上传处理，拒绝排满时 HTTP429/503；实际容量测试后调参 |
| 输出 GLB | 生产候选保持 32 MiB。2026-12-23 实测静态 GLB 原始 150 万面在互动画面可安全降至 100 万面预算内；AI 返回 GLB 校验最多 150 万三角面、单 accessor 450 万、合计 700 万、纹理像素 3200 万。原始模型保留；精确单模型上限仍 100 万面，精确场景 150 万面。约 40 MB 单例诊断不构成 48 MiB 正式放行，禁止盲目提高限制 |
| 六视角 PNG | 每张≤8 MiB，V2.3 默认固定 512×360、8-bit RGB/RGBA PNG；更改须双方统一部署配置并以该分辨率验收，必须完整解码，无原模型 |
| 视频 Session | 空闲 10 min 回收；传播进行时有界续期，设置绝对生命周期和最大活跃会话，不无限驻留 |
| 分割/传播 | 初始传播服务处理 120s / 网关 155s / 前端 165s；其他同步调用设明确 connect/read/overall timeout、按真实体验调整 |
| Worker | 每 Worker 同时占用执行名额2、全域4；image_video 与 text 各2、全域新启动2/60s（PG 可热调）；Worker 本进程 cap 和 PG global/类别配额缺一不可，独立回执轮询及交付核验有有界 I/O 池。上游状态轮询初始30s / 5s～120s 带 jitter 退避；lease 240s/heartbeat30s，异常对账保留未确认释放的名额 |
| 用户轮询 | 任务中心有活动任务时每60s；详情5s（需要时）；离页、不可见、请求仍在途或全部终态时停止/降频。只查 PG，不触发 AI |

### 1.6 上传缓冲、部署资源与发布前验收

每请求原件/结构化 selection 与 HTTP multipart parser 的额外占用均必须计入限制。建议先做流式 spoolfile，文件部分只保留有限小缓冲（例如每流 1 MiB），大文件使用专用磁盘 emptyDir 而非内存；原件写入前先验证元数据与队伍，逐 chunk hash/计数后再解析，解码也有界。以 2 个上传/Pod、请求最大 250 MB 估计，最少原始缓冲约 500 MB；考虑解码临时文件、副本、清理重启释放及安全余量，初始专用临时空间 ≥1 GiB/Pod（现有 128 MiB /tmp 不足），最终以实测磁盘峰值重新配置；所有其他服务对解码缓存分别限制。必须独立限制 multipart field bytes/数量、头长度、并发与总临时字节。空间不足或达到并发上限时在创建 attempt 之前拒绝，不泄露上游异常；清理失败要监控。服务器实际支持的媒体容量取网关、API、模型与 Render 所有真实限额的最小可验值，不能只调一个上限。

### 1.7 时间、坐标和输入完整性

图片方向经 EXIF 校正；归一化 x/y 基于校正后有效像素矩形，原点左上，0≤x,y≤1，至少一个正点，完整点集。二值 mask 背景 0、目标 255，不含原图内容。实际 PNG 完整解码并验证像素值及尺寸，生成 mask 必须非空，预览追踪丢失允许全黑。

视频使用同一确定的显示顺序及相对首帧的 PTS 微秒，VFR 不依赖 FPS。服务端与浏览器以同一可见视频轨、应用容器 edit list/方向之后的真实展示顺序为准，减去双方首个实际展示样本 PTS；浏览器 seek 后需等待实际帧展示并以时间轴映射，不能用 seek 请求时间冒充显示时间。正式联调必须覆盖文件非零起始 PTS、edit list、VFR、浏览器与解码器视图方向一致。后端正向核对原媒体 SHA、实际 frameCount、所有 frameIndex 的真实 PTS、校正宽高、16 个独立非空 mask，并禁止重复帧号。选定 mask 和原文件在前端按 revision 原子冻结；用户换素材/修改后不得提交旧结果。提交不依赖视频 Session。后台可验证文件对应性与数据结构，但在会话已经关闭且未要求签名证明的契约下，不宣称可以从 mask 本身证明目标语义或模型生成来源。按本契约后台只验证合法二值 Mask 及其结构对应性；不得用该内容证明模型可信来源。若另要求模型签发的 provenance，则为新增安全契约，本版不假装已有此能力。

## 2. 完整状态与时序

### 2.1 浏览器到生成

```mermaid
sequenceDiagram
    participant F as Browser
    participant S as Image2CAD
    participant P as Workshop API
    participant M as MinIO
    participant W as Image Worker
    alt image
        F->>S: POST image/segment
        S-->>F: width height maskBase64
    else video
        F->>S: POST video/upload
        F->>S: POST video/segment
        F->>S: POST video/propagate
        S-->>F: revision selected 16 or reason
        F->>S: POST video/masks on demand
        F->>S: POST video/close
    end
    F->>P: POST job/create (file + selection)
    P->>M: verified source and selection
    P->>P: PG atomically queued, attempt 1
    P-->>F: JobResult queued
    W->>S: POST reconstruction/execute same attempt ID
    loop receipt only, no browser sync
        W->>S: POST reconstruction/receipt
        S-->>W: state
    end
    S->>M: GLB plus six PNG at assigned keys
    W->>M: validate all seven objects before pending_review
    F->>P: POST job/list/detail
    F->>P: POST job/preview (attempt fenced)
    F->>P: POST job/decide save or discard
```

### 2.2 AI 权威状态及名额（不是用户审核状态）

```mermaid
stateDiagram-v2
    [*] --> accepted
    accepted --> running
    accepted --> failed
    running --> delivering: 推理资源已实际释放
    running --> failed: 权威终止
    delivering --> succeeded: 七件完成
    delivering --> failed: 交付终止
    succeeded --> [*]
    failed --> [*]
```

| state | 确认条件 | AI 名额 |
|---|---|---|
| accepted | 执行 ID 和规范化请求已持久记录，未启动重复计算 | 占用 |
| running | 已进入推理，或仍未证实资源释放 | 占用 |
| delivering | 推理实际结束且 GPU/计算名额已释放，交付中；不会重进 running | 释放 |
| succeeded | 七件已提交完整且此执行不再写 | 释放（若未释放则一次性释放） |
| failed | 权威终止，资源确已释放且不会再写；errorCode、errorMessage 必填 | 释放一次 |
| unknown | 仅查询观测：无法确认、未找到或暂时失联；不写入真实状态 | 保留最后已确认名额；未释放时不得主动释放 |

取消没有单独接口，只有模型端能**确定终止**才可将其回执为 failed 并给 CANCELLED，一旦 terminal 不再写；不因浏览器离开或超时触发取消。Worker 接入须单独映射 delivering 为已释放名额、尚未完成上传的执行阶段；现有仅 terminal 才释放的实现需要按本版更新。Worker 记录 lastConfirmedState（可初始未确认），unknown/503/网络超时只更新观测和下次查询，不改变已确认状态，也不自动开新 attempt。若首次收到 delivering/succeeded/failed，也释放一次；accepted/running 首次观察直接确认，状态可合法跳过中间环节。成功终态必须验证 requestId、确权来源与状态转移；即使不能验收某个输出件，已证实计算结束仍须释放，交付/资产状态独立核对。重复/乱序 receipt、旧 attempt 对新 attempt 无效；终态与 delivering 不允许倒退。能可靠复用计算结果的交付重试在 delivering 内由模型服务继续补齐同一组输出；若确认终止交付失败，才返回 failed/DELIVERY_FAILED 并停止所有写入。无法证明资源终止时告警对账，绝不为了腾空 slots 盲目 release。执行记录保留期必须覆盖所有已 admission 但未完成对账的 attempt（不能仅按 age 删除运行中/unknown），并大于可恢复窗口、最长生成和灾难恢复周期；模型端不能用短 TTL/进程内缓存实现执行幂等。建议终态回执保留至少 30 天，离线告警和人工恢复必须在保留期内完成。

### 2.3 工作台业务 phase 与并发

```mermaid
stateDiagram-v2
    [*] --> uploading
    uploading --> upload_failed
    upload_failed --> uploading: 同 requestId 完整重传
    uploading --> queued: 原件校验及 attempt 1
    queued --> running: Worker 获得 admission
    running --> pending_review: 七件读回验证完成
    running --> failed: 权威失败或确定交付失败
    failed --> queued: canRetry 且新 attempt
    pending_review --> saved
    pending_review --> discarded
```

| 状态 | attemptNo | 说明 |
|---|---:|---|
| uploading | 0 | 尚无执行，上传进度为前端实际发送字节，不伪造 AI progress |
| upload_failed | 0 | 输入未验完；重传同 job/create requestId |
| queued/running | ≥1 | PG 已受理，可安全离页；running 包含 delivering/对账/平台核验 |
| pending_review | ≥1 | 只在七件全部验收、当前 attempt 已确认后 |
| failed | ≥1 | 权威终止或确定性平台交付失败；errorCode；未确认结束不进入 failed |
| saved/discarded | ≥1 | 已决定的终态，不覆盖决定，不新增版本 |

PG 原子领取、同一 log/attempt 唯一有效 lease，短事务比较全域/类别/本 Worker/窗口 admission，实际持有中的执行计入配额；外部 I/O 不持有 DB 事务。Worker 完成一次计算状态确认后主动触发新任务领取，若为空闲使用有上限的退避和数据库通知作为可选加速，不将固定 N 分钟作为任务消费节拍；回执轮询与任务领取是两种不同活动。提交开始前能证明从未发送时，保留同一 admitted attempt 继续发送，或权威 pre-send 失败并释放；不得清空 admitted_at、重复计算新启动额度。网络提交结果未知后先查询 receipt。若 provider 经过真实故障测试确认 durable exact idempotency（跨所有服务副本的唯一持久记录，原子受理且执行副作用可按 execution ID 恢复），可在其明确保留期内按同一执行 UUID/规范摘要及相同输出键受控重送原 execute（不会新增执行或 admission）；无法证明强幂等时保持对账，禁止盲目重送。任何故障路径均不得因网络超时或租约到期把 unknown 当成失败释放；禁止随意生成替代 ID。lease 过期只授权新负责者继续对账，**不代表上游结束**。每次状态修改以 attempt＋fence compare-and-set，旧 worker 写入无效。成功回执和资产核验分开；交付慢不持有已释放 GPU 名额。终态失败若输入仍有效、权限满足、无并行 attempt，可新建 attempt 履行原 job；若 delivery 重取可不用 GPU，应先在原执行 delivering 阶段恢复。所有重试/决定幂等并可审计，删除是软删除；MinIO 已保存资产仍留存。PG 只保留唯一活动 attempt；客户端过期 attempt 不可更改当前结果。

### 2.4 MinIO 协议：模型团队只使用平台指定的完整键

平台配置私有 bucket、队伍/Job/Asset 归属、ASCII key。team ID 已经全局唯一，路径不再额外包含 event ID；赛事/官网权限仍由 PG 验证，实际键由平台分配，Model Service 不解析权限。input.bucket,mediaKey,selectionKey,mediaSha256,selectionSha256 明确给定；output.bucket,modelKey,views.front/back/left/right/top/bottom 是七个完整、互不相同的 key，**不传 prefix，不要求模型推导路径**。示例沿用 V2.1 目录形状（平台可在不改变接口字段的前提下调整）；一个 attempt 使用预先保留唯一 asset ID，重试新 attempt 新输出键，旧执行不能写新键。模型只读当次输入，输出采用 If-None-Match: * 条件创建；同键已有时必须读取实际对象并比较 SHA-256、长度、类型，完全相同才算幂等成功，否则停止并核对，绝不无条件覆盖。模型先持久化拟交付 manifest，部分写入可在 delivering 按原 manifest 恢复；终态先持久化再回响应，之后不得继续写入。禁止从上游任意自报 bucket/key 发起读取，仅允许已分配的私有 bucket 和键。服务凭据由部署 Secret 配置，MinIO least privilege 仅授予模型服务所需私有路径读写权；任意用户输入不得直接获得对象权限，凭据不进 API 请求或日志。平台读回验证 size、SHA、MIME、GLB 2.0 真实结构/资源与引用合法性（不止魔数；仅允许内嵌 BIN/bufferView，禁止外部 URI、网络/本地文件加载，结构/顶点/纹理/解码资源限制按 Render 真实加载验收）、6 PNG 完整解码及约定坐标方向；仅对象存在/ETag/上游自报 succeeded 不足以验收。相同视角内容允许在对称模型中真实相同；**七个 key 必须不同**，不能按像素哈希是否不同来判断视角正确。方向约定必须双方用同一个不对称已知模型实测。以实际 Render GLB 世界坐标为准：+X 右、+Y 上、+Z 前（Front 相机位于 +Z 侧）。GLB 原生 Y-up 保持不变；URDF ROS Z-up 到 GLB 世界采用 (x,y,z) → (x,z,-y)，仅进行一次坐标变换，禁止不同组件重复翻转。相机位置为目标中心沿下表轴方向偏移，向目标中心看、正交投影、同一尺寸边界和 padding，图像右方向为 forward×up。依据现有 renderer.ANGLES 与 camera-up 代码；上下相机的 up 均为 -Z，必须与实际编辑器标定一致。不把生成 GLB 发给浏览器。

| view | 相机所在工作台轴 | 相机 up | 图像向右对应轴 |
|---|---|---|---|
| front | +Z | +Y | +X |
| back | -Z | +Y | -X |
| left | -X | +Y | +Z |
| right | +X | +Y | -Z |
| top | +Y | -Z | +X |
| bottom | -Y | -Z | -X |

上传阶段临时私有数据用 requestId+digest+upload_fence 控制，未完整不得入队。Workshop 对 normalized name/sourceType/selection SHA 与媒体 SHA 计算服务端指纹；selectionSha256 是最终持久 UTF-8 JSON 的真实字节 SHA-256，不要求浏览器计算跨语言 canonical JSON；模型读取后验证字节值。浏览器声明媒体 SHA 不能替代服务器真实流式 SHA 计算。以随机 owner 和到期时间 + 单调 fence 认领上传，临时键按 jobs/{jobId}/input/{uploadFence}-{uploadOwner}/source.ext 和 selection.json 隔离；上传完成通过 PG compare-and-set 检查 owner/fence/指纹且事务提交 input、attempt=1 和 queued，失败清理仅删除该 owner 拥有且 PG 未引用的临时键。相同内容重传可复用已验证文件，但旧 owner 的提交永远无效。失败原输入默认保留权威终止后24小时，执行/unknown/收集中不得清理；核验成功后可回收原生成输入，不删除保存的模型或既有组装引用。不得通过挂起对象创建永久可见的模型版本。资产保存后的编辑覆盖与 AI 初次生成是不同操作：对同一逻辑 assetId 以及同一资产目录的 candidate/{opId}/ 中的候选整套文件（GLB 或 URDF/model、所有依赖、尺寸/关节预设、assembly 数据及六视图）先完整校验，再通过 PG 一次 compare-and-set 指针切换。旧对象在无引用且过安全期之后才回收；失败时继续只读原完整 manifest，重启可对账，用户没有历史版本，并且不会读到半套新旧文件。此处不增 Image2CAD API，编辑服务接口和资产更新协议另由工作台内部契约实现。

## 3. Image2CAD Service：8 个接口


| 编号 | POST Endpoint | 通道 | 用途 |
|---|---|---|---|
| 3.2.1 | `/api/v1/image/segment` | A | 图片点选及修正 |
| 3.2.2 | `/api/v1/video/upload` | A | 视频上传与初始化 |
| 3.2.3 | `/api/v1/video/segment` | A | 视频关键帧点选及修正 |
| 3.2.4 | `/api/v1/video/propagate` | A | 双向传播及自动选择16帧 |
| 3.2.5 | `/api/v1/video/masks` | A | 按需读取预览 Mask 批次 |
| 3.2.6 | `/api/v1/video/close` | A | 主动释放视频会话 |
| 3.2.7 | `/api/v1/reconstruction/execute` | B | 执行一次模型重建 |
| 3.2.8 | `/api/v1/reconstruction/receipt` | B | 读取内部执行回执 |


### 3.2.1 · POST `/api/v1/image/segment` · 图片点选及修正


**通道 A | multipart/form-data | 不要求 Authorization，按网络边界限制**

每次发送原图与完整正负点，单目标、无会话。浏览器按本地请求序号丢弃迟到响应。成功只返回原尺寸与 Mask，不返回画像、objectId、revision、帧号或置信度。


**请求字段**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `requestId` | string (uuid) | 是 | 调用方幂等 UUIDv4；重发同一操作保持不变 |
| `points` | Point[] | 是 | 项数≥1；项数≤64 |
| `file` | binary | 是 | 文件分段；示例 @xx 是文档表示，不是实际字符串 |

**请求示例**

```json
{
  "requestId": "3f837f9a-de59-460d-a899-f66be787b366",
  "points": [
    {
      "x": 0.2,
      "y": 0.2,
      "positive": true
    }
  ],
  "file": "@part.png"
}
```

**成功 data：`ImageMask`**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `width` | integer | 是 | 校正方向后的原尺寸，px；总像素不超过 16,777,216；≥1；≤8192 |
| `height` | integer | 是 | 校正方向后的原尺寸，px；总像素不超过 16,777,216；≥1；≤8192 |
| `maskBase64` | string | 是 | 标准 Base64 灰度 PNG，无 data URI；解码不超过 2 MiB；长度≥12；长度≤2796204 |

```json
{
  "code": 0,
  "message": "Success",
  "data": {
    "width": 2,
    "height": 2,
    "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
  }
}
```

**失败示例（HTTP 200）**

```json
{
  "code": 422,
  "message": "At least one positive point is required.",
  "data": null
}
```


### 3.2.2 · POST `/api/v1/video/upload` · 视频上传与初始化


**通道 A | multipart/form-data | 不要求 Authorization，按网络边界限制**

真实解码后才返回可用会话，frameCount 是实际可显示帧数，不是容器声明值；durationUs 包含最后一帧。framePtsUs 是实际显示帧的完整 PTS 数组，长度等于 frameCount，首项 0 且严格递增，末项小于 durationUs；浏览器使用 requestVideoFrameCallback 实际 mediaTime，而非 currentTime 或平均 FPS；按浏览器首个展示样本 mediaTime 作为偏移量，归一化到首帧 PTS=0 的同一展示时间轴，转换微秒并在相邻 PTS 区间定位。多轨、不一致 edit list/PTS、非单调时间轴、浏览器不支持而无法确认一致时拒绝并提示用户转码，不靠近似选帧。上传超时用原 requestId 重发，实际媒体摘要相同才复用仍有效的 session；过期的原 requestId 返回 HTTP 200 code=410，不得悄悄创建替代会话；用户重新选择或重启上传时生成新 requestId。


**请求字段**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `requestId` | string (uuid) | 是 | 调用方幂等 UUIDv4；重发同一操作保持不变 |
| `file` | binary | 是 | 文件分段；示例 @xx 是文档表示，不是实际字符串 |

**请求示例**

```json
{
  "requestId": "3f837f9a-de59-460d-a899-f66be787b366",
  "file": "@clip.mp4"
}
```

**成功 data：`VideoSession`**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `videoId` | string | 是 | 模型服务签发的 128-bit 以上随机视频能力标识；不得泄露；长度≥22；长度≤128 |
| `width` | integer | 是 | 校正方向后的原尺寸，px；总像素不超过 16,777,216；≥1；≤8192 |
| `height` | integer | 是 | 校正方向后的原尺寸，px；总像素不超过 16,777,216；≥1；≤8192 |
| `frameCount` | integer | 是 | 实际显示帧数；初始预算；≥1；≤18000 |
| `framePtsUs` | integer[] | 是 | 项数≥1；项数≤18000 |
| `durationUs` | integer | 是 | 初始最大显示时间 180 秒；≥1；≤180000000 |
| `expiresAt` | string (date-time) | 是 | UTC RFC 3339，Z 结尾 |
| `frameRateMode` | constant / variable | 是 | 真实解码时间轴类型；不得依平均 FPS 推算帧 |
| `averageFps` | number | 条件/可选 | 仅供显示的平均帧率，可省略；≥1e-06；≤240 |

```json
{
  "code": 0,
  "message": "Success",
  "data": {
    "videoId": "uM3Jr3Q_t9VbWm7dYfP94A",
    "width": 2,
    "height": 2,
    "frameCount": 16,
    "framePtsUs": [
      0,
      40000,
      80000,
      120000,
      160000,
      200000,
      240000,
      280000,
      320000,
      360000,
      400000,
      440000,
      480000,
      520000,
      560000,
      600000
    ],
    "durationUs": 640000,
    "expiresAt": "2026-12-23T01:30:00Z",
    "frameRateMode": "constant",
    "averageFps": 25
  }
}
```

**失败示例（HTTP 200）**

```json
{
  "code": 422,
  "message": "Unsupported video format.",
  "data": null
}
```


### 3.2.3 · POST `/api/v1/video/segment` · 视频关键帧点选及修正


**通道 A | application/json | 不要求 Authorization，按网络边界限制**

首次 expectedRevision=0 禁止 objectId；后续必须提供当前 objectId 且 expectedRevision≥1。原子版本比较，成功仅递增一次；同 requestId 重播原结果。修正使旧传播、旧 preview cache、selected 失效。传播时修正提交可取消旧传播或排队，旧传播结束不得覆盖新 revision。


**请求字段**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `requestId` | string (uuid) | 是 | 调用方幂等 UUIDv4；重发同一操作保持不变 |
| `videoId` | string | 是 | 模型服务签发的 128-bit 以上随机视频能力标识；不得泄露；长度≥22；长度≤128 |
| `expectedRevision` | integer | 是 | ≥0；≤2147483647 |
| `frameIndex` | integer | 是 | 从 0 开始的实际显示帧序号；不超出实际 frameCount；≥0；≤17999 |
| `points` | Point[] | 是 | 项数≥1；项数≤64 |
| `objectId` | string | 条件/可选 | 不透明 ID，区分大小写；长度≥1；长度≤128 |

**请求示例**

```json
{
  "requestId": "3f837f9a-de59-460d-a899-f66be787b366",
  "videoId": "uM3Jr3Q_t9VbWm7dYfP94A",
  "expectedRevision": 0,
  "frameIndex": 0,
  "points": [
    {
      "x": 0.2,
      "y": 0.2,
      "positive": true
    }
  ]
}
```

**修正示例**

```json
{
  "requestId": "e1d63076-5221-435e-8d44-883340712345",
  "videoId": "uM3Jr3Q_t9VbWm7dYfP94A",
  "expectedRevision": 1,
  "frameIndex": 0,
  "points": [
    {
      "x": 0.2,
      "y": 0.2,
      "positive": true
    }
  ],
  "objectId": "O1"
}
```

**成功 data：`VideoHit`**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `objectId` | string | 是 | 不透明 ID，区分大小写；长度≥1；长度≤128 |
| `revision` | integer | 是 | 分割修订号，成功修改递增；≥1；≤2147483647 |
| `width` | integer | 是 | 校正方向后的原尺寸，px；总像素不超过 16,777,216；≥1；≤8192 |
| `height` | integer | 是 | 校正方向后的原尺寸，px；总像素不超过 16,777,216；≥1；≤8192 |
| `mask` | FrameMask | 是 | 见业务规则 |

```json
{
  "code": 0,
  "message": "Success",
  "data": {
    "objectId": "O1",
    "revision": 1,
    "width": 2,
    "height": 2,
    "mask": {
      "frameIndex": 0,
      "ptsUs": 0,
      "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
    }
  }
}
```

**失败示例（HTTP 200）**

```json
{
  "code": 409,
  "message": "Mask revision changed.",
  "data": null
}
```


### 3.2.4 · POST `/api/v1/video/propagate` · 双向传播及自动选择16帧


**通道 A | application/json | 不要求 Authorization，按网络边界限制**

单 revision 同时只允许一个 propagation；相同 requestId 超时后查询式重放，未完成返回业务 409 后退避；新 revision 抢占旧结果的可见性。成功 true 必须精确 16 个非空 mask、帧号和 PTS 严格升序、在真实视频内且不同帧；validFrameCount≤frameCount。false 时 selected=[]、reasonCode 必填，不允许降级成单帧；角度不足仅在模型具备可靠检测后返回。


**请求字段**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `requestId` | string (uuid) | 是 | 调用方幂等 UUIDv4；重发同一操作保持不变 |
| `videoId` | string | 是 | 模型服务签发的 128-bit 以上随机视频能力标识；不得泄露；长度≥22；长度≤128 |
| `revision` | integer | 是 | 分割修订号，成功修改递增；≥1；≤2147483647 |
| `objectId` | string | 是 | 不透明 ID，区分大小写；长度≥1；长度≤128 |

**请求示例**

```json
{
  "requestId": "3f837f9a-de59-460d-a899-f66be787b366",
  "videoId": "uM3Jr3Q_t9VbWm7dYfP94A",
  "objectId": "O1",
  "revision": 1
}
```

**成功 data：`Propagation`**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `revision` | integer | 是 | 分割修订号，成功修改递增；≥1；≤2147483647 |
| `frameCount` | integer | 是 | ≥1；≤18000 |
| `validFrameCount` | integer | 是 | ≥0；≤18000 |
| `canGenerate` | boolean | 是 | 见业务规则 |
| `selected` | FrameMask[] | 是 | 项数≥0；项数≤16 |
| `reasonCode` | INSUFFICIENT_VALID_FRAMES / TRACKING_LOST / INSUFFICIENT_VIEW_COVERAGE | 条件/可选 | 最后一项仅在模型团队具有可靠判定能力后启用 |

```json
{
  "code": 0,
  "message": "Success",
  "data": {
    "revision": 1,
    "frameCount": 16,
    "validFrameCount": 16,
    "canGenerate": true,
    "selected": [
      {
        "frameIndex": 0,
        "ptsUs": 0,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 1,
        "ptsUs": 40000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 2,
        "ptsUs": 80000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 3,
        "ptsUs": 120000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 4,
        "ptsUs": 160000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 5,
        "ptsUs": 200000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 6,
        "ptsUs": 240000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 7,
        "ptsUs": 280000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 8,
        "ptsUs": 320000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 9,
        "ptsUs": 360000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 10,
        "ptsUs": 400000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 11,
        "ptsUs": 440000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 12,
        "ptsUs": 480000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 13,
        "ptsUs": 520000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 14,
        "ptsUs": 560000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 15,
        "ptsUs": 600000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      }
    ]
  }
}
```

**不可生成示例**

```json
{
  "code": 0,
  "message": "Success",
  "data": {
    "revision": 1,
    "frameCount": 16,
    "validFrameCount": 12,
    "canGenerate": false,
    "reasonCode": "INSUFFICIENT_VALID_FRAMES",
    "selected": []
  }
}
```

**失败示例（HTTP 200）**

```json
{
  "code": 409,
  "message": "Propagation already in progress.",
  "data": null
}
```


### 3.2.5 · POST `/api/v1/video/masks` · 按需读取预览 Mask 批次


**通道 A | application/json | 不要求 Authorization，按网络边界限制**

请求 count 1–30，响应同时受 8 MiB UTF-8 JSON 总量约束；允许提前结束，从 nextStart 继续；必须有进度，空批只允许 start=frameCount 且无 nextStart。以帧号连续升序返回，目标消失用全黑 mask；超出帧数拒绝。缓存命中同 revision，旧响应丢弃。预览批不得替代 selected。


**请求字段**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `videoId` | string | 是 | 模型服务签发的 128-bit 以上随机视频能力标识；不得泄露；长度≥22；长度≤128 |
| `revision` | integer | 是 | 分割修订号，成功修改递增；≥1；≤2147483647 |
| `objectId` | string | 是 | 不透明 ID，区分大小写；长度≥1；长度≤128 |
| `start` | integer | 是 | ≥0；≤18000 |
| `count` | integer | 是 | ≥1；≤30 |

**请求示例**

```json
{
  "videoId": "uM3Jr3Q_t9VbWm7dYfP94A",
  "objectId": "O1",
  "revision": 1,
  "start": 0,
  "count": 2
}
```

**成功 data：`MaskBatch`**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `revision` | integer | 是 | 分割修订号，成功修改递增；≥1；≤2147483647 |
| `items` | FrameMask[] | 是 | 项数≥0；项数≤30 |
| `nextStart` | integer | 条件/可选 | 从 0 开始的实际显示帧序号；不超出实际 frameCount；≥0；≤17999 |

```json
{
  "code": 0,
  "message": "Success",
  "data": {
    "revision": 1,
    "items": [
      {
        "frameIndex": 0,
        "ptsUs": 0,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 1,
        "ptsUs": 40000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      }
    ],
    "nextStart": 2
  }
}
```

**失败示例（HTTP 200）**

```json
{
  "code": 410,
  "message": "Video session expired.",
  "data": null
}
```


### 3.2.6 · POST `/api/v1/video/close` · 主动释放视频会话


**通道 A | application/json | 不要求 Authorization，按网络边界限制**

videoId 本身幂等。格式有效且会话已关闭／过期／不存在时统一成功，不泄露存在性；关闭时阻止新推理，已在途安全停止或完成后释放，禁止阻塞永久。断网依空闲回收，关闭不影响已保存原件及 selected 的正式提交。


**请求字段**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `videoId` | string | 是 | 模型服务签发的 128-bit 以上随机视频能力标识；不得泄露；长度≥22；长度≤128 |

**请求示例**

```json
{
  "videoId": "uM3Jr3Q_t9VbWm7dYfP94A"
}
```

**成功 data：`Ack`**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `done` | true | 是 | 见业务规则 |

```json
{
  "code": 0,
  "message": "Success",
  "data": {
    "done": true
  }
}
```

**失败示例（HTTP 200）**

```json
{
  "code": 422,
  "message": "Invalid video ID.",
  "data": null
}
```


### 3.2.7 · POST `/api/v1/reconstruction/execute` · 执行一次模型重建


**通道 B | application/json | 不要求 Authorization，按网络边界限制**

Worker 按 PG admission 获取名额后调用；同一 requestId 代表一次 attempt，先持久化幂等受理，再启动实际计算；重发原内容返回当前回执，绝不二次启动。输入原件与 selection 摘要逐字节验证。只创建指定七键，不自行推导路径；受理唯一索引与持久 request fingerprint 在发起推理之前提交。execute 不返回 unknown 作为成功受理；故障用传输或业务错误。若 ACK 丢失先 receipt 查询；仅在模型端已验收的持久精确重放协议和保留期限内，可受控重送完全相同请求（同 ID、同摘要、同七键），绝不换 ID 或新 attempt。


**请求字段**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `requestId` | string (uuid) | 是 | 调用方幂等 UUIDv4；重发同一操作保持不变 |
| `sourceType` | image / video | 是 | 见业务规则 |
| `input` | Input | 是 | 见业务规则 |
| `output` | Output | 是 | 见业务规则 |

**请求示例**

```json
{
  "requestId": "3f837f9a-de59-460d-a899-f66be787b366",
  "sourceType": "video",
  "input": {
    "bucket": "workshop-private",
    "mediaKey": "robotic_workshop/3d_workbench/T001/2026/12/23/jobs/J001/input/1-4b5bf115-1f2d-48a5-af3e-613bfdc4108a/source.mp4",
    "selectionKey": "robotic_workshop/3d_workbench/T001/2026/12/23/jobs/J001/input/1-4b5bf115-1f2d-48a5-af3e-613bfdc4108a/selection.json",
    "mediaSha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "selectionSha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
  },
  "output": {
    "bucket": "workshop-private",
    "modelKey": "robotic_workshop/3d_workbench/T001/2026/12/23/assets/A001/model.glb",
    "views": {
      "front": "robotic_workshop/3d_workbench/T001/2026/12/23/assets/A001/previews/front.png",
      "back": "robotic_workshop/3d_workbench/T001/2026/12/23/assets/A001/previews/back.png",
      "left": "robotic_workshop/3d_workbench/T001/2026/12/23/assets/A001/previews/left.png",
      "right": "robotic_workshop/3d_workbench/T001/2026/12/23/assets/A001/previews/right.png",
      "top": "robotic_workshop/3d_workbench/T001/2026/12/23/assets/A001/previews/top.png",
      "bottom": "robotic_workshop/3d_workbench/T001/2026/12/23/assets/A001/previews/bottom.png"
    }
  }
}
```

**成功 data：`ExecuteReceipt`**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `requestId` | string (uuid) | 是 | 调用方幂等 UUIDv4；重发同一操作保持不变 |
| `state` | accepted / running / delivering / succeeded / failed | 是 | 见业务规则 |
| `progress` | number | 条件/可选 | 仅真实可知的进度；未知省略；≥0；≤1 |
| `files` | Artifact[] | 条件/可选 | 项数≥7；项数≤7 |
| `errorCode` | string | 条件/可选 | 稳定英文机器错误码；长度≥1；长度≤64 |
| `errorMessage` | string | 条件/可选 | 面向用户的简洁英文文案，无堆栈、凭证；长度≥1；长度≤512 |

```json
{
  "code": 0,
  "message": "Success",
  "data": {
    "requestId": "3f837f9a-de59-460d-a899-f66be787b366",
    "state": "accepted"
  }
}
```

**失败示例（HTTP 200）**

```json
{
  "code": 409,
  "message": "Request payload mismatch.",
  "data": null
}
```


### 3.2.8 · POST `/api/v1/reconstruction/receipt` · 读取内部执行回执


**通道 B | application/json | 不要求 Authorization，按网络边界限制**

只读，不触发计算，也不新建 requestId。终态回执须先落持久记录，重复查询返回同一终态及完整原始 manifest/error 摘要；unknown 是观测结果，不覆盖平台上一次确认状态。delivering 表明计算资源已实际释放且不得重新进入推理；失败是权威终态且无后续写入。succeeded 必须七键与 execute 完全一致，模型/视图逐字节验证；平台核验完成前不得看到 pending_review。


**请求字段**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `requestId` | string (uuid) | 是 | 调用方幂等 UUIDv4；重发同一操作保持不变 |

**请求示例**

```json
{
  "requestId": "3f837f9a-de59-460d-a899-f66be787b366"
}
```

**成功 data：`Receipt`**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `requestId` | string (uuid) | 是 | 调用方幂等 UUIDv4；重发同一操作保持不变 |
| `state` | accepted / running / delivering / succeeded / failed / unknown | 是 | 见业务规则 |
| `progress` | number | 条件/可选 | 仅真实可知的进度；未知省略；≥0；≤1 |
| `files` | Artifact[] | 条件/可选 | 项数≥7；项数≤7 |
| `errorCode` | string | 条件/可选 | 稳定英文机器错误码；长度≥1；长度≤64 |
| `errorMessage` | string | 条件/可选 | 面向用户的简洁英文文案，无堆栈、凭证；长度≥1；长度≤512 |

```json
{
  "code": 0,
  "message": "Success",
  "data": {
    "requestId": "3f837f9a-de59-460d-a899-f66be787b366",
    "state": "succeeded",
    "files": [
      {
        "key": "robotic_workshop/3d_workbench/T001/2026/12/23/assets/A001/model.glb",
        "bytes": 520000,
        "sha256": "0000000000000000000000000000000000000000000000000000000000000000",
        "contentType": "model/gltf-binary"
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
      }
    ]
  }
}
```

**回执的其他合法分支（每个独立）**

```json
[
  {
    "code": 0,
    "message": "Success",
    "data": {
      "requestId": "3f837f9a-de59-460d-a899-f66be787b366",
      "state": "running",
      "progress": 0.65
    }
  },
  {
    "code": 0,
    "message": "Success",
    "data": {
      "requestId": "3f837f9a-de59-460d-a899-f66be787b366",
      "state": "delivering"
    }
  },
  {
    "code": 0,
    "message": "Success",
    "data": {
      "requestId": "3f837f9a-de59-460d-a899-f66be787b366",
      "state": "unknown"
    }
  },
  {
    "code": 0,
    "message": "Success",
    "data": {
      "requestId": "3f837f9a-de59-460d-a899-f66be787b366",
      "state": "failed",
      "errorCode": "DELIVERY_FAILED",
      "errorMessage": "Artifacts could not be delivered."
    }
  }
]
```

**失败示例（HTTP 200）**

```json
{
  "code": 503,
  "message": "Receipt temporarily unavailable.",
  "data": null
}
```


## 4. Workshop Backend：6 个接口（公共任务中心）


| 编号 | POST Endpoint | 通道 | 用途 |
|---|---|---|---|
| 4.2.1 | `/api/v1/job/create` | C | 确认生成，完整输入后才入队 |
| 4.2.2 | `/api/v1/job/list` | C | 公共任务中心分页筛选与状态统计 |
| 4.2.3 | `/api/v1/job/detail` | C | 公共任务详情 |
| 4.2.4 | `/api/v1/job/retry` | C | 原任务安全重试 |
| 4.2.5 | `/api/v1/job/preview` | C | 读取指定执行版本的单张预览 |
| 4.2.6 | `/api/v1/job/decide` | C | 保存或废弃指定执行 |


### 4.2.1 · POST `/api/v1/job/create` · 确认生成，完整输入后才入队


**通道 C | multipart/form-data | 仅此通道要求 Authorization: Bearer token**

同一 requestId＋actor/workspace/规范化元数据及 mediaSha256 绑定一个 Job。先保留 uploading attemptNo=0；按大小、格式、摘要、真实解码及 Mask 校验所有输入，私有 MinIO 暂存完整且读回后才在 PG 同一事务建 attempt=1/queued。上传失败为 upload_failed attemptNo=0；回原页面且仍持有原 File、selection、原 requestId 时完整重传同输入，不用 job/retry。若页面关闭已丢失原数据，不能伪造原 requestId 或重新跑 AI；只能由用户开启新的上传操作。上传中同键请求只返回 uploading 当前状态，不抢占有效 owner；后台使用 upload fence、owner、到期时间和独立暂存键，防止旧请求在超时后提交。


**请求字段**

**ImageGenerateRequest**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `requestId` | string (uuid) | 是 | 调用方幂等 UUIDv4；重发同一操作保持不变 |
| `name` | string | 是 | 模型名称后缀，去除首尾空白；不要带系统前缀或路径分隔符；长度≥1；长度≤128 |
| `sourceType` | image | 是 | 见业务规则 |
| `mediaSha256` | string | 是 | 实际内容 SHA-256 小写十六进制 |
| `selection` | ImageSelection | 是 | 见业务规则 |
| `file` | binary | 是 | 文件分段；示例 @xx 是文档表示，不是实际字符串 |
**VideoGenerateRequest**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `requestId` | string (uuid) | 是 | 调用方幂等 UUIDv4；重发同一操作保持不变 |
| `name` | string | 是 | 模型名称后缀，去除首尾空白；不要带系统前缀或路径分隔符；长度≥1；长度≤128 |
| `sourceType` | video | 是 | 见业务规则 |
| `mediaSha256` | string | 是 | 实际内容 SHA-256 小写十六进制 |
| `selection` | VideoSelection | 是 | 见业务规则 |
| `file` | binary | 是 | 文件分段；示例 @xx 是文档表示，不是实际字符串 |

**请求示例**

```json
{
  "requestId": "3f837f9a-de59-460d-a899-f66be787b366",
  "name": "LoadPort",
  "sourceType": "image",
  "mediaSha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "selection": {
    "width": 2,
    "height": 2,
    "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
  },
  "file": "@part.png"
}
```

**视频提交完整例（16 帧）**

```json
{
  "requestId": "e1d63076-5221-435e-8d44-883340712345",
  "name": "Wafer Gripper",
  "sourceType": "video",
  "mediaSha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  "selection": {
    "objectId": "O1",
    "revision": 1,
    "width": 2,
    "height": 2,
    "frameCount": 16,
    "masks": [
      {
        "frameIndex": 0,
        "ptsUs": 0,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 1,
        "ptsUs": 40000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 2,
        "ptsUs": 80000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 3,
        "ptsUs": 120000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 4,
        "ptsUs": 160000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 5,
        "ptsUs": 200000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 6,
        "ptsUs": 240000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 7,
        "ptsUs": 280000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 8,
        "ptsUs": 320000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 9,
        "ptsUs": 360000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 10,
        "ptsUs": 400000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 11,
        "ptsUs": 440000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 12,
        "ptsUs": 480000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 13,
        "ptsUs": 520000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 14,
        "ptsUs": 560000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 15,
        "ptsUs": 600000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      }
    ]
  },
  "file": "@clip.mp4"
}
```

```bash
curl -X POST "$ORIGIN/api/v1/job/create" \
  -H "Authorization: Bearer $TOKEN" \
  -F requestId=3f837f9a-de59-460d-a899-f66be787b366 -F name=LoadPort -F sourceType=image \
  -F mediaSha256="$MEDIA_SHA256" \
  -F 'selection=<selection.json;type=application/json' -F file=@part.png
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
    "attemptNo": 1,
    "phase": "queued"
  }
}
```

**上传失败查询可见的 JobResult**（此时并未生成）

```json
{
  "code": 0,
  "message": "Success",
  "data": {
    "jobId": "J001",
    "attemptNo": 0,
    "phase": "upload_failed",
    "errorCode": "UPLOAD_INTERRUPTED"
  }
}
```

**失败示例（HTTP 200）**

```json
{
  "code": 422,
  "message": "Expected valid selection and matching media.",
  "data": null
}
```


### 4.2.2 · POST `/api/v1/job/list` · 公共任务中心分页筛选与状态统计


**通道 C | application/json | 仅此通道要求 Authorization: Bearer token**

统一 image/video/text；sourceType=image_video 时同时筛选 image 与 video。查询只读 DB，按队伍、keyword、sourceType 做基础集，keyword 为字面 case-insensitive 子串（SQL 参数绑定，转义 %, _ 和反斜线，禁止用户 keyword 变成通配表达式），summary 忽略 phase；total 和 items 再应用 phase，均用同一个一致性快照。创建时间倒序、jobId 倒序稳定排序；空页保留 total 与 summary，8 个状态数均返回。示例为完整匹配页；total 与 summary.running 一致。


**请求字段**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `page` | integer | 是 | ≥1；≤1000000 |
| `pageSize` | 9 / 18 / 36 | 是 | 见业务规则 |
| `keyword` | string | 条件/可选 | 按模型名不区分大小写的字面子串匹配；长度≥1；长度≤128 |
| `sourceType` | image / video / image_video / text | 条件/可选 | 筛选值 image_video 同时选择 image 和 video；返回来源仍为实际类型 |
| `phase` | uploading / upload_failed / queued / running / pending_review / failed / saved / discarded | 条件/可选 | 见业务规则 |

**请求示例**

```json
{
  "page": 1,
  "pageSize": 9,
  "keyword": "Gripper",
  "sourceType": "video",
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
      "uploading": 1,
      "upload_failed": 1,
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
        "sourceType": "video",
        "phase": "running",
        "attemptNo": 1,
        "progress": 0.65,
        "createdBy": "NT001",
        "createdAt": "2026-12-23T01:20:00Z",
        "updatedAt": "2026-12-23T01:25:00Z",
        "canRetry": false
      },
      {
        "jobId": "J000",
        "name": "SINGLE-Robot Gripper",
        "sourceType": "video",
        "phase": "running",
        "attemptNo": 1,
        "progress": 0.65,
        "createdBy": "NT001",
        "createdAt": "2026-12-23T01:19:00Z",
        "updatedAt": "2026-12-23T01:25:00Z",
        "canRetry": false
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


### 4.2.3 · POST `/api/v1/job/detail` · 公共任务详情


**通道 C | application/json | 仅此通道要求 Authorization: Bearer token**

读取最新执行与资产决定；不直接调用 AI、不启动任务。失败返回 code=0、phase=failed、errorCode/errorMessage；canRetry 由后台依当前权利、权威终态、输入有效且无活动 attempt 判断，列表与详情的提示来自同一 PG 状态和输入有效期快照，不对每行做外部 HEAD。真正 retry 时再次锁定验证输入存在/完整、上游终止和权限。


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
| `sourceType` | image / video / text | 是 | 公共任务实际来源；Text2CAD 创建另有规范 |
| `createdBy` | string | 是 | 不透明 ID，区分大小写；长度≥1；长度≤128 |
| `createdAt` | string (date-time) | 是 | UTC RFC 3339，Z 结尾 |
| `updatedAt` | string (date-time) | 是 | UTC RFC 3339，Z 结尾 |
| `canRetry` | boolean | 是 | 后端给出的当前可重试操作权限与条件 |
| `errorMessage` | string | 条件/可选 | 面向用户的简洁英文文案，无堆栈、凭证；长度≥1；长度≤512 |
| `inputExpiresAt` | string (date-time) | 条件/可选 | UTC RFC 3339，Z 结尾 |

```json
{
  "code": 0,
  "message": "Success",
  "data": {
    "jobId": "J001",
    "name": "SINGLE-Wafer Gripper",
    "sourceType": "video",
    "phase": "failed",
    "attemptNo": 2,
    "createdBy": "NT001",
    "createdAt": "2026-12-23T01:20:00Z",
    "updatedAt": "2026-12-23T01:25:00Z",
    "canRetry": true,
    "errorCode": "GENERATION_TIMEOUT",
    "errorMessage": "Model generation timed out.",
    "inputExpiresAt": "2026-12-24T01:25:00Z"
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


### 4.2.4 · POST `/api/v1/job/retry` · 原任务安全重试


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


### 4.2.5 · POST `/api/v1/job/preview` · 读取指定执行版本的单张预览


**通道 C | application/json | 仅此通道要求 Authorization: Bearer token**

仅当前 attempt、已验完整的 pending_review/saved、未软删除资产，由同队或授权管理员读取；读取开始时固定当前 PG manifest＋资产 revision 与 attempt，私有桶读取完成后，再次核对授权、同 revision/manifest、状态和未软删除，任一变化拒绝（HTTP 200 code=409 或不可见 404），前端刷新并重新请求。不得从旧 manifest 返回已替换字节。读取授权线性化点为最终核验；不能承诺撤销已发出的 bytes。成功 HTTP200 image/png，不暴露 model key；失败 HTTP200 JSON 业务错误。浏览器 POST Blob，Content-Type 分流，及时 revoke。


**请求字段**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `jobId` | string | 是 | 不透明 ID，区分大小写；长度≥1；长度≤128 |
| `attemptNo` | integer | 是 | ≥1；≤2147483647 |
| `view` | front / back / left / right / top / bottom | 是 | 统一规范模型坐标系的六个正交视角 |

**请求示例**

```json
{
  "jobId": "J001",
  "attemptNo": 2,
  "view": "front"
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


### 4.2.6 · POST `/api/v1/job/decide` · 保存或废弃指定执行


**通道 C | application/json | 仅此通道要求 Authorization: Bearer token**

仅当前 pending_review；同一事务锁 job/asset，持久记录决定的 actor、requestId、规范化摘要和稳定响应；save 可传名称后缀，省略沿用任务名；系统统一 SINGLE-，不搬文件不造版本。discard 禁止 name，仅标记不可见。不允许并发 save/discard 双赢；同 requestId+同 payload 重放原决定快照（assetId、state、当时决定的名称），即使后续资产改名或软删；只有原决定的同 actor、同 workspace、同 requestId 且同 payload 可重放快照。决定已完成后不同 requestId 一律业务409（包括相同动作），UI 刷新；同 requestId 但 actor/范围/动作/名称不一致不能冒用原响应。跨资产相同作用域的决定键也禁止复用。


**请求字段**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `jobId` | string | 是 | 不透明 ID，区分大小写；长度≥1；长度≤128 |
| `attemptNo` | integer | 是 | ≥1；≤2147483647 |
| `requestId` | string (uuid) | 是 | 调用方幂等 UUIDv4；重发同一操作保持不变 |
| `action` | save / discard | 是 | 见业务规则 |
| `name` | string | 条件/可选 | 模型名称后缀，去除首尾空白；不要带系统前缀或路径分隔符；长度≥1；长度≤128 |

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

## 5. 嵌套数据结构及验证边界

字段表中 `条件/可选` 必须结合接口条件及 OpenAPI JSON Schema；例如修正必须 objectId，生成成功必须七件，失败任务须 errorCode，列表可重试信息由后端判断。下面列出公共嵌套类型。


### Point

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `x` | number | 是 | ≥0；≤1 |
| `y` | number | 是 | ≥0；≤1 |
| `positive` | boolean | 是 | true 选中，false 排除 |

### FrameMask

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `frameIndex` | integer | 是 | 从 0 开始的实际显示帧序号；不超出实际 frameCount；≥0；≤17999 |
| `ptsUs` | integer | 是 | 相对首个显示帧 PTS，微秒（整数）；≥0；≤9007199254740991 |
| `maskBase64` | string | 是 | 标准 Base64 灰度 PNG，无 data URI；解码不超过 2 MiB；长度≥12；长度≤2796204 |

### ImageSelection

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `width` | integer | 是 | 校正方向后的原尺寸，px；总像素不超过 16,777,216；≥1；≤8192 |
| `height` | integer | 是 | 校正方向后的原尺寸，px；总像素不超过 16,777,216；≥1；≤8192 |
| `maskBase64` | string | 是 | 标准 Base64 灰度 PNG，无 data URI；解码不超过 2 MiB；长度≥12；长度≤2796204 |

### VideoSelection

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `objectId` | string | 是 | 不透明 ID，区分大小写；长度≥1；长度≤128 |
| `revision` | integer | 是 | 分割修订号，成功修改递增；≥1；≤2147483647 |
| `width` | integer | 是 | 校正方向后的原尺寸，px；总像素不超过 16,777,216；≥1；≤8192 |
| `height` | integer | 是 | 校正方向后的原尺寸，px；总像素不超过 16,777,216；≥1；≤8192 |
| `frameCount` | integer | 是 | ≥16；≤18000 |
| `masks` | FrameMask[] | 是 | 项数≥16；项数≤16 |

### Input

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `bucket` | string | 是 | 部署配置的私有 bucket；长度≥3；长度≤63 |
| `mediaKey` | string | 是 | 平台指定完整私有 S3 对象键，不是 URL；长度≥1；长度≤1024 |
| `selectionKey` | string | 是 | 平台指定完整私有 S3 对象键，不是 URL；长度≥1；长度≤1024 |
| `mediaSha256` | string | 是 | 实际内容 SHA-256 小写十六进制 |
| `selectionSha256` | string | 是 | 实际内容 SHA-256 小写十六进制 |

### Output

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `bucket` | string | 是 | 部署配置的私有 bucket；长度≥3；长度≤63 |
| `modelKey` | string | 是 | 平台指定完整私有 S3 对象键，不是 URL；长度≥1；长度≤1024 |
| `views` | OutputViews | 是 | 见业务规则 |

### OutputViews

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `front` | string | 是 | 平台指定完整私有 S3 对象键，不是 URL；长度≥1；长度≤1024 |
| `back` | string | 是 | 平台指定完整私有 S3 对象键，不是 URL；长度≥1；长度≤1024 |
| `left` | string | 是 | 平台指定完整私有 S3 对象键，不是 URL；长度≥1；长度≤1024 |
| `right` | string | 是 | 平台指定完整私有 S3 对象键，不是 URL；长度≥1；长度≤1024 |
| `top` | string | 是 | 平台指定完整私有 S3 对象键，不是 URL；长度≥1；长度≤1024 |
| `bottom` | string | 是 | 平台指定完整私有 S3 对象键，不是 URL；长度≥1；长度≤1024 |

### Artifact

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `key` | string | 是 | 平台指定完整私有 S3 对象键，不是 URL；长度≥1；长度≤1024 |
| `bytes` | integer | 是 | 实际文件长度；PNG 每张最多 8 MiB，GLB 本版协商默认 32 MiB；≥1；≤33554432 |
| `sha256` | string | 是 | 实际内容 SHA-256 小写十六进制 |
| `contentType` | model/gltf-binary / image/png | 是 | 见业务规则 |

### JobSummary

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `jobId` | string | 是 | 不透明 ID，区分大小写；长度≥1；长度≤128 |
| `attemptNo` | integer | 是 | ≥0；≤2147483647 |
| `phase` | uploading / upload_failed / queued / running / pending_review / failed / saved / discarded | 是 | 见业务规则 |
| `progress` | number | 条件/可选 | 仅真实可知的进度；未知省略；≥0；≤1 |
| `errorCode` | string | 条件/可选 | 稳定英文机器错误码；长度≥1；长度≤64 |
| `name` | string | 是 | 模型显示名称，系统加 SINGLE- 前缀（生成单体）；长度≥8；长度≤135 |
| `sourceType` | image / video / text | 是 | 公共任务实际来源；Text2CAD 创建另有规范 |
| `createdBy` | string | 是 | 不透明 ID，区分大小写；长度≥1；长度≤128 |
| `createdAt` | string (date-time) | 是 | UTC RFC 3339，Z 结尾 |
| `updatedAt` | string (date-time) | 是 | UTC RFC 3339，Z 结尾 |
| `canRetry` | boolean | 是 | 后端给出的当前可重试操作权限与条件 |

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

## 6. 生产验收：Schema＋跨对象业务验证

以下是冻结前必测清单。配套 OpenAPI 3.1.0 采用 JSON Schema 2020-12、additionalProperties=false、条件必填、类型和范围、精确选帧/交付件数。JSON Schema 无法判断实际像素、解码时间轴、不同对象键、跨请求/事务权限或名额，必须执行后端业务校验，不把 schema 校验通过当作联调通过。

| # | 验收场景 | 期望 |
|---|---|---|
| 01 | 14 POST，无任何 GET | 路径稳定；A/B无额外 Authorization，C有效 Bearer |
| 02 | A/B 错误转发工作台 Token、公网执行接口 | 网关不转发，B 内网路由 |
| 03 | 缺失/无效/过期 C Token | HTTP401 |
| 04 | 伪造 X-Workspace-Id 或访问他队资产 | 禁止，不 fallback；后端 scope |
| 05 | HTTP 200 业务错误 / 非200 / preview JSON blob | warning / error / 正确解析 |
| 06 | 图片只返回尺寸+Mask，非法多余字段 | 拒绝 objectId、revision 等非声明字段 |
| 07 | 无正点、坐标越界或超过64点 | 拒绝 |
| 08 | 视频重复上传、超时、过期 | 同键复用/恢复，过期重置 |
| 09 | 初选传 objectId、修正不传 objectId | 拒绝 |
| 10 | 传播时修正、迟到旧 revision、重复 requestId | 不覆盖新状态，不重复传播 |
| 11 | canGenerate=true 却不是16帧 / 同一帧重复 | 拒绝 |
| 12 | frameCount=2、validFrameCount=16 | 拒绝不一致；使用真实解码数据 |
| 13 | canGenerate=false 缺 reason 或仍返回 selected | 拒绝 |
| 14 | VFR、PTS错位、尺寸错配、空 mask 生成输入 | 拒绝；全黑只允许预览 |
| 15 | Batch 超字节上限、30帧大图 | 截止并推进 nextStart；不允许死循环 |
| 16 | 重复 close、断网退出 | 幂等关闭或空闲回收 |
| 17 | 断上传后关闭页面，原件未完整 | attempt=0，不入队；同 ID 完整重传 |
| 18 | media SHA 与实际字节不符/同 ID 不同内容 | 422 / 409；无重复任务 |
| 19 | 四 Worker 同抢任务、限额下调 | PG 原子限额；不抢占执行中资源 |
| 20 | execute ACK 丢失、requestId 不同内容 | 不盲目重投；同键回执或冲突 |
| 21 | unknown+computeFinished=true | Schema 拒绝，未知不释放名额 |
| 22 | 可信 delivering 前/后、乱序回执 | 确认资源结束才释放一次，状态不倒退 |
| 23 | 七键有重复、错 key、只有6件或误类型 | 拒绝；核对每项分配键 |
| 24 | PNG/MIME/size/hash、GLB头或结构伪造 | 实际读回拒绝；不进入审核 |
| 25 | 前/背/左右/上下方向错 | 非对称模型逐图验证，禁止仅凭文件名 |
| 26 | delivery 异常、只写半套、服务重启 | 不可见；同一执行补齐或确认失败 |
| 27 | keyword、sourceType、phase、页码越界 | summary 忽略 phase；total 与 items 一致 |
| 28 | 输入过期/活动执行/旧 attempt 的 retry 或 preview | 后端再校验，拒绝不安全操作 |
| 29 | 两队员并发 save/discard、同键重送、可选改名 | 一次决定；稳定身份、无重复资产、不改已决定名称 |
| 30 | MinIO 故障、PG 重启、网络超时、4 Pod 压测 | 观察 P95、CPU/内存、恢复与无丢单，真实环境验收 |
| 31 | 入队前旧上传 owner 延迟完成 | fence 拒绝，独立暂存键无交叉删除 |
| 32 | 第一次收到 delivering/failed/succeeded 和重复终态 | 同一 attempt 只释放一次，未确认不得释放 |
| 33 | 同 ID 重提交与 receipt unknown、模型重启 | 强幂等前提下同 ID 精确重放；不产生第二个执行；未证实则禁止重放及释放 |
| 34 | 资产覆盖第 1～7 件任意失败以及 PG 提交前后断线 | 同 ID 指针 cutover 原子；只读完整旧套或新套，永久不暴露中间态 |
| 35 | image_video 联合筛选、不同最大页大小、关键字和多队权限 | 返回实际 image/video 记录；summary 与 total 使用一致快照 |
| 36 | 多队成员无默认队伍／伪造队伍头 | 明确选择或拒绝；不偷偷返回其他队伍 |
| 37 | 视角 PNG 颜色／尺寸／SHA／像素内容；不对称模型 | 六张完整、与规定相机和默认分辨率匹配；对称模型允许图像 hash 相等 |
| 38 | 网关限制 A 未认证入口、B 内网精确路由、预览授权和软删除 | 不接受不可控公网计算、跨队访问、前端原模型下载 |

### V2.2 → V2.3 变更摘要

- 与九表 PG V2.3 状态/并发设计收敛：upload owner+fence、精确单次 GPU 名额释放、强幂等受控同 ID 重放、终态记录、资产多对象原子指针切换；HTTP 业务冲突统一 code409 而非 HTTP409。
- image_video 联合任务来源筛选；执行响应与查询回执区分 unknown，规范六视角相机轴与默认像素尺寸；补安全、资源和恢复验收门槛。

以下既有 V2.1→V2.2 变更仍保留：

- 单图结果与正式 selection 独立；video 保留 revision，补真实解码信息、首次/修正约束、不可生成原因、批次字节预算、关闭幂等。
- 重建 output 删除冗余 prefix，仍由平台指定七个完整键；receipt 新增 delivering、移除 computeFinished，unknown 仅观测。
- 输入 SHA 绑定和上传失败 attempt=0；共同任务 list/detail/retry/preview/decide 明确定义，列表覆盖 text、名称/搜索/创建信息/8状态统计、后端 canRetry、attempt-fenced preview，以及保存可选名称。
- 无 API/Table/Container 数量增加；URL 仍 v1；本次契约作为独立开发基线；正式上线之前仍须通过第 6 节真实验收。模型团队必须实际确认 16 帧、六视角方向和输出资源预算；Text2CAD 创建另签契约，尚未假定其生成输入。模型服务负责持久幂等、权威终态和 delivering 恢复能力；平台负责 Worker/PG/MinIO。官方身份 Token 格式/权限接口以真实官网为准。上述未验事项不是 schema 测试所能证明。
