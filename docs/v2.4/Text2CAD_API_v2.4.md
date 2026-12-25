# Text2CAD 开发接口规范 · V2.4
2026-12-24 ｜ HTTP API v1 ｜ 平台联合开发契约候选（未切换正式服务）

**结论：Text2CAD 复用 Image2CAD V2.4 的 PG 任务、启动授权、异步回调及七视图交付机制，但不复制 GPU 每 Pod 单任务约束。** 文档包含九个 POST 路径：Text2CAD Service 两个私网入口（描述品质检查、生成分发），Workshop Backend 六个浏览器入口与一个内部公共 callback。新任务固定 URDF ZIP，单次提交先检查，未通过不建 Job。双方不需要新增数据库或独立分发表。

## 0. V2.3 → V2.4 变更总览

| 项目 | V2.3 | V2.4 推荐 |
|---|---|---|
| 生成 | Text provider factory，旧 receipt adapter | 快速受理，原子 claim，异步 terminal callback；保留旧模式直到联调通过 |
| 模型 | GLB 或 URDF ZIP（历史格式由 options 决定） | 新任务固定 URDF ZIP，不让用户选择格式；真实七 PNG 视角，旧 GLB 资产／已受理任务保留相容 |
| 描述品质 | 无强制检查 | 单次提交先调用 Prompt Check，失败原地修改建议，只有通过才建立 Job |
| 容量 | PG 全局/来源/Worker 约束 | Text 仅以 PG 的来源总量为业务容量上限；保留平台 global 安全上限与分发速率，Worker 技术 I/O 有界但不绑定 provider Pod |
| Provider | 独立同事服务；无确认的公开 API | 固定私网 POST contract；不要求 provider PG 或一 Pod 一任务 |
| PG | 九张业务表 | 复用 Image2CAD V2.4 的同一 attempt/callback/配额字段，扩展 text scope 协议开关；无需新增表 |

设计原则：最小必要设计，生产级可靠性。只新增对安全、一致性、故障恢复、真实业务有必要的接口或字段；代码与文档、真实测试必须保持一致。

## 1. 模块职责与公共规范
### 1.1 模块定位
用户在 Text2CAD 输入文字（例如“制作一个用于搬运晶圆的双指平行夹爪，具有可调整开合关节”）与模型名称，不选择格式，新任务固定 URDF ZIP（含运动定义及相依 Mesh，可在编辑器调整关节）。平台后端先检查描述品质，失败显示修改建议而不创建任务。旧 GLB 资产和已受理任务继续兼容。用户先验收七张实际渲染 PNG，再储存并尺寸矫正或废弃。生成时绝不把原始档下载/传给浏览器。Text2CAD Service 负责实际生成、命令/模型验证、防止不受信任生成代码逃逸、输出和七视图，自行调度 API key；Workshop 管任务、配额、权限、持久化结果与审核；Render Service 只用于平台用户交互，不供 Text2CAD 生成链路调用。

### 1.2 HTTP、路径与调用通道

| 通道 | 调用方 → 接收方 | API | 认证 |
|---|---|---|---|
| B | Text Worker → Text2CAD Service | POST /api/v1/generation/execute | 受控私网可信 workload；不转发浏览器 token |
| B2 | Workshop API → Text2CAD Service | POST /api/v1/generation/prompt-check | 受控私网可信 workload，不公开、不转发浏览器 token |
| C | Browser → Workshop API | POST /api/v1/job/text-create、list、detail、retry、preview、decide | 官网 Authorization: Bearer；可选 X-Workspace-Id |
| D | Text2CAD → Workshop API | POST /api/v1/job/callback | 受保护私网真实 Text workload identity；非浏览器接口 |

全为 POST，路径 /api/v1/{feature}/{function}，请求参数在 body。C 按官网验证队伍归属、默认唯一队伍及 Admin 跨队权限；Admin 禁止替队伍报名。B、B2 与 D 用固定配置 HTTPS Origin、隔离的私网入口和真实可信来源；不能通过 UUID、Origin、源 IP 猜测或客户端自报 header 认证。共享 D 接口首先从独立且不重叠的可信 Image/Text workload 身份解析来源（直接互斥可信 peer CIDR 或受保护代理验证的身份；拒绝重叠配置），按来源专有 wire schema 校验，之后在 PG 锁 global→该 source→job 并核对实际 attempt.source_type；不能通过 UUID/PG 推导或自报来源代替认证；对外网关精确拒绝 D/B/B2，禁止 /api/v1/job/* 公共 wildcard。K8s L3/L4 NetworkPolicy 不检查 URI；由受保护 ingress/listener 或 mTLS 代理限制，剥除外部身份/转发头，仅接受真实可信代理/peer。不新增业务 token 字段；若隔离做不到禁止启用。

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
| 浏览器/execute JSON | ≤1 MiB 请求，prompt 1..32000 Unicode code points（trim 后） |
| Prompt Check | 用户通常等待 10–60 秒；后端整体异步期限 300 秒（包含 connect/read），Gateway route ≥360 秒，前端 text-create 单独 390 秒；回应≤64KiB，无 DB 连接或生成许可等待；独立有界 I/O 配额 |
| execute ACK/callback/receipt JSON | ≤64 KiB；execute 整体 15s，connect 5s，grant 窗口45s；不是生成耗时 |
| 模型 | 新任务 32 MiB URDF ZIP，旧受理 GLB 兼容；ZIP解压/文件数/路径依赖/三角面限制按实际平台 Render 验收 |
| 视图 | 每张完整 512×360 单帧 RGB/RGBA PNG≤8 MiB，RGBA 不得全透明；六正交+等角七张；不同 key 必须，内容可因对称相同 |
| Text 并发 | text.maxActive 依据 API key 的实测并行生成能力，初值2仅联调建议；不以 Pod/worker 复制数推导 |
| 分发 | maxStarts/windowSeconds 初值2/60s（非固定轮询间隔），所有来源用同一 PG 计量 |
| 异常对账 | 默认900s无终态后每60s加 jitter 只读已分配的 receiptKey；继续保留未确认 permit |

### 1.6 部署资源与发布门槛
API-key 限额和租户/API 调度由 Text2CAD Service 实现并负责。Workshop 的配置限制正在执行的 Text job 总量，不强制同一 Text Pod 只能生成一笔，也不要求 Worker 和 Pod 一一对应。一个 Text job 可能触发多个 LLM HTTP/Tool 请求，不能把 Workshop job 并发数当成 API-key 实际 RPM/TPM；同事需在 provider 内实现 key 并发、速率、退避及预算，提交实测能力和上游 429/超时处理证据。多个 Pod 共用同一 API key 时须使用 provider 已有共享额度控制，或严格划分互斥 key/预算以确保全域 RPM/TPM；不允许每 Pod 独立假设享有全部额度。此为 provider 职责，不要求 Workshop 新建表。Workshop 不共享/存储 API 密钥。所有用户任务不是无限制系统命令；生成脚本在隔离低权限沙箱执行，禁止网络/主机访问，限制 CPU、内存、磁盘和超时；模型与 ZIP 进行实际结构检查。禁止在模型文件内保留外部资源地址、路径逃逸或生成脚本。未完成同事端正式多副本联测和权限边界前保持 legacy。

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
    F->>P: POST job/text-create (name,prompt,locale)
    P->>DB: 短交易，驗證身份／隊伍及既有 requestId
    alt 原已受理且指紋一致
        P-->>F: 原 Job 收據，不重複檢查
    else 新提交
        P->>S: POST generation/prompt-check
        Note over F,S: 機器人動效，通常等待 10–60 秒；無假百分比
        S-->>P: passed / feedback
        alt 品質不足
            P-->>F: code0 passed=false + feedback；不建 Job
        else 品質通過
            P->>DB: 重新授權＋原子建立固定 URDF job/attempt/asset
            P-->>F: queued
            W->>DB: reserve global+text permit / dispatchId
            W->>S: POST generation/execute (immutable input and keys)
            S->>P: callback claim (request/dispatch/execution/digest)
            P->>DB: atomic current-epoch ownership
            P-->>S: granted
            S-->>W: accepted
            S->>L: asynchronous generation (provider manages key capacity)
            L-->>S: result
            S->>S: validate URDF ZIP and render seven views
            S->>P: optional delivering (actual generation stopped)
            P->>DB: release once
            S->>M: create 8 immutable outputs + terminal receipt
            S->>P: callback succeeded or failed
            P->>DB: durable terminal / release once
            P-->>S: ACK
            W->>M: exact assigned keys / integrity validation
            W->>DB: pending_review only if all verified
            F->>P: POST job/list or detail
            F->>P: POST job/preview (7 actual views)
            F->>P: POST job/decide (save or discard)
        else 檢查服務錯誤／逾時
            P-->>F: 503/504；不建 Job
        end
    end
```
模型服务可在 claim 前返回明确 busy（例如 API key 已达预算或暂不可用）。claim 被拒绝则绝不开始计算。Worker 收到 ACK 后释放短 HTTP 请求，但 PG Text permit 保持到真实停止；不能因 accepted 即释放 API-key 对应的生成容量。

### 2.2 状态与并发
```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> submitting: PG atomic reserve
    submitting --> queued: explicit busy or ungranted revoke
    submitting --> running: claim
    submitting --> reconciling: ACK ambiguous
    reconciling --> queued: epoch never granted, deadline expired
    reconciling --> running: claim exists
    running --> delivering: actual generation stopped
    running --> verifying: terminal succeeded
    delivering --> verifying: terminal succeeded
    running --> failed: terminal failed
    delivering --> failed: terminal failed
    verifying --> pending_review: 8 objects verified
    verifying --> failed: invalid delivery
    pending_review --> saved
    pending_review --> discarded
```
SQL attempt state retains submitting/running/reconciling/verifying/succeeded/failed; delivering is a provider_state; user phase remains running through verification. active = admitted_at present and released_at NULL. Effective new Text headroom = min(global cap - global active, text cap - Text active), max(0,...), plus shared source/global rolling rate windows. A Text job can use several LLM calls; provider owns its API-key scheduler. No per-Text-Pod "one" check, no worker per-task lifetime connection, no binding a job to a specific HTTP replica. Worker limits are I/O executor throughput safeguards only; Text business permits do not stay assigned to an arbitrary Worker process as capacity policy. Actual PG admission/release remains atomic independent of how many Worker replicas.
### 2.3 业务 phase 与审核
新建 Text 无上传阶段（公共 list 仍可查询其它来源）。队列 queued；预占/生成/交付/核验 running；核验成功 pending_review；用户决定 saved/discarded；确定失败 failed。前端只按 Job API 查询 PG，在活跃任务时轮询；不打 provider 状态接口，不扫 MinIO。保存/废弃与计算并发无关。用户重试只在权威终态允许，旧 attempt 不可写新资产键。源任务 input_payload 已在 PG，不重复上传；不得将 prompt 当成 MinIO key。
### 2.4 存储协议
Text 无媒体输入对象；PG input_payload 为 `{prompt,options}`，实际输出路径由平台明确分配，私有 bucket 下采用现有队伍唯一 ID namespace。modelKey 后缀 GLB 为 model.glb，URDF 为 robot.zip，7 个 views.*.png 与 attempt 专属 receiptKey 一共9个互不相同的 key。所有结果写入前验证权限、身份和当前执行上下文。条件创建 If-None-Match:*；同键已有必须 hash/bytes/MIME 完全相同，禁止覆盖冲突；模型服务无 Delete/List/非 AI 路径权限（部署支持时）。先写完整八文件，再写 ≤64 KiB 最终 receipt.json（等于终态 callback 无 envelope），随后 callback。失败时必须确认 computation 和 future writes 全部停止；若 MinIO 挂掉可直接发送权威 failed；两处都挂保留 permit，异常告警。平台只访问给定键，不自报 URL 或路径；校验真实字节/格式/解码/可引用资源，成功才显示。失败/废弃清理仅已确定停止、无引用且过安全期的分配对象，receipt独立保留≥30天。用户编辑保存仍按同 logical assetId 原子替换整套 manifest，不建立用户可见历史版本。

URDF ZIP：仅一个确定的扩展 URDF 根及完整依赖；按现有 generated_delivery 安全验证器，只接受扩展 .urdf、实际引用的 .glb、binary .stl、.png/.jpg/.jpeg；用户导入路径的 DAE/OBJ 等更广泛支持不意味着生成交付路径支持，后续仅经独立安全与实际 Render 测试后扩展；禁止外部 URI/network、路径穿越、重复/歧义依赖、symlink、加密包、解压炸弹、脚本及未支持 Xacro。生成 ZIP 必须是真正标准 ZIP（先 zipfile.is_zipfile 后深层 `_read_zip` 验证 exact bytes；不是仅 XML 声明 MIME=application/zip，不隐式包装/替换已验 hash 的对象；callback 路径拒绝原始 XML，legacy 行为保留）。现行预算：≤256条目、展开≤64 MiB、URDF XML≤2 MiB、单纹理≤4 MiB、模型档案≤32 MiB；每一依赖真实加载及关节合法性仍按实际验证器与 Render 验收；超过限额失败，不能伪装成 GLB。GLB 必须真实 GLB 2.0，内嵌资源、合法 mesh/纹理，无任意外部 URI。生成 ZIP 为标准 ZIP，不是用户导入 7z；模型本体只有一个对象键。

## 3. Text2CAD Service：2 个接口

| ID | Method & Path | 功能 | 调用者 |
|---|---|---|---|
| 3.2.1 | POST /api/v1/generation/execute | 快速分发一次固定 URDF 生成（历史 GLB 兼容） | Text Worker |
| 3.2.2 | POST /api/v1/generation/prompt-check | 生成前描述品质检查 | Workshop Backend |

### 3.2.1 · POST `/api/v1/generation/execute` · 快速分发文本模型生成

**通道 B | application/json | 私网 Text2CAD Service**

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

**业务执行规则。** Text Worker 先在 PG 预占 global、text permit 与共享速率窗口后才发短 HTTP；provider 不必有本地一任务限制，只需确认已接收、真实能以受控 API key 执行。provider 创建一次性 executionId，按请求计算摘要，然后调用 D claim；只在明确得到 grant 后启动一次生成。先收到 claim 后收到 execute ACK、ACK 丢失或重复请求均不能重启计算。如果未取得 grant 不得执行，即使本地仍有 payload。明确 preclaim BUSY、授予窗口超时且 PG 证明未授权才能退回队列，保留同 requestId/输入/输出，下一次换 dispatchId；其它情况永远不能只凭短超时或 429 释放已授权 permit。短 ACK 非最终结果，也不等所有 LLM 请求完成。真实长期任务由 D callback 更新。

### 3.2.2 · POST `/api/v1/generation/prompt-check` · 描述品質檢查

**通道 B2 | application/json | 私网 Text2CAD Service | 不接浏览器。**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| requestId | UUIDv4 | 是 | 沿用平台提交的追踪識別；不可當作授權／唯一快取鍵 |
| prompt | string | 是 | 与实际生成相同的规范 Unicode 原文，1..32000，禁止非法控制字符 |
| locale | string | 否 | 平台18语系之一（默认 zh-TW），仅供建议语言，不改变品质判定 |

```json
{"requestId":"45ba51f1-64f8-4c7d-a7db-ff5a271b2061","prompt":"設計用於晶圓搬運的平行夾爪，兩指開合行程 30 mm。","locale":"zh-TW"}
```

HTTP 200，品质符合：

```json
{"code":0,"message":"Success","data":{"passed":true,"feedback":[]}}
```

HTTP 200，品质需修改（正常结果，非错误）：

```json
{"code":0,"message":"Success","data":{"passed":false,"feedback":["請補充夾持物件尺寸與安裝介面。"]}}
```

`passed=true` 必须 feedback 空数组；`passed=false` 必须1..5条1..512字符的纯文字、可操作建议，不提供分数或未经用户确认自动改写。请求／响应严格 JSON，无未知字段、重复键、非法 Unicode，响应≤64KiB。检查只分析模型描述，**不启动 CAD 生成，不占用 Worker 的生成配额，不创建 PG Job**。固定私网服务自行控制模型 API Key 的实际并发，检查服务的短期 I/O 独立有界。真实服务通常10–60秒，平台候选整体期限300秒；错误、畸形回应或逾时均失败关闭（503/504/429等真实 HTTP 错误或明确非零业务 code），不得假称通过。

## 4. Workshop Backend：7 个接口（6 公共任务 + 1 内部 Callback）

| ID | POST 路径 | 通道 | 作用 |
|---|---|---|---|
| 4.2.1 | /api/v1/job/text-create | C | 单次提交：先检查描述，品质通过才入队 |
| 4.2.2 | /api/v1/job/list | C | 公共分页/筛选/统计 |
| 4.2.3 | /api/v1/job/detail | C | 公共详情 |
| 4.2.4 | /api/v1/job/retry | C | 原任务安全重试 |
| 4.2.5 | /api/v1/job/preview | C | 指定预览 |
| 4.2.6 | /api/v1/job/decide | C | 储存/废弃 |
| 4.2.7 | /api/v1/job/callback | D | 共享启动授权、执行状态和终态 |

### 4.2.1 · POST `/api/v1/job/text-create` · 建立文字生成任务

建立前於同一工作區檢查 SINGLE- 模型名稱；已儲存、上傳中、生成中、待驗收名稱不可重複。promptCheck 前檢查，通過後排程交易再檢查。HTTP 200 code=409 提示更名，無新任務入列；原 requestId 重放仍可取得已提交結果。


**通道 C | application/json | Authorization: Bearer**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| requestId | UUIDv4 | 是 | 同一用户请求重放保持 ID |
| name | string | 是 | 1..128，trim/NFC，禁止路径分隔符、控制字元、系统 SINGLE-/ASSEMBLY- 前缀 |
| prompt | string | 是 | trim 后 1..32000 个 Unicode code point，允许 tab/CR/LF，不接受其它控制字元、代理码位 |
| locale | string | 否 | 18语系之一，默认 zh-TW。新请求不接受 options/format，后端固定 URDF ZIP。旧已受理严格匹配指纹的重放保留兼容 |

**请求示例**
```json
{
  "requestId": "f1e565c5-6c45-4e7c-a88c-76794c8ac71d",
  "name": "Wafer Parallel Gripper",
  "prompt": "設計一個晶圓搬運用雙指平行夾爪，開合行程 30 mm。",
  "locale": "zh-TW"
}
```

**通过品质检查并建立任务，成功 data：JobResult（保持既有成功结构）：** jobId 不透明 ID、attemptNo=1、phase=queued（精确同请求重放原稳定接受快照）。限流/排队只控制 dispatch，不因一时无执行配额丢弃已接受任务。
**success**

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

**品质不足（code0 正常分支、不创建 Job）**

```json
{"code":0,"message":"Success","data":{"passed":false,"feedback":["請補充夾爪的最大開口與夾持物件尺寸。"]}}
```

**failure**

```json
{
  "code": 422,
  "message": "Enter a valid generation prompt.",
  "data": null
}
```


**业务规则。** 先验证身份、队伍、canonical name/prompt 和既有 requestId 收据。严格匹配已受理请求即返回原 Job 收据（即使 checker 暂不可用）；冲突409，不重复检查或创建任务。新请求释放 PG 连接后异步调用 B2，判定不通过时只返回反馈，无 generation_jobs、job_execute_log、assets 记录；错误或逾时失败关闭。若同一并发重放已经成功创建任务，优先返还已持久收据。品质通过后重新验证当前身份/队伍和 source admission，使用既有锁、唯一请求指纹及单次事务创建固定 URDF ZIP job、attempt、staging asset，分配九键，原子防重复。新任务私有资料记录最小品质检查证明（服务端检查时间／原文摘要／策略），不新增 PG 表，Worker execute 仅投影规范 prompt/options，固定 options.format=urdf。旧已受理 GLB 与原指纹、旧失败重试保持语义，不默默转 URDF；新检查通过的同 job 不变 prompt 可安全重试。停止新入口允许合法已持久收据重放，不允许新建。模型名系统 SINGLE- 前缀；prompt 不入日志、MinIO key 或直接执行。

**前端交互。** 保留一颗「提交生成」按钮；移除格式选项，等待期间小機器人追逐 CAD 方块、显示真实 10–60 秒提示（无假百分比），15秒后温和提示；拒绝品质时保留原文本并就地显示反馈，修改后以新 requestId 提交；未修改且回應不确定以同 requestId 重试。成功必须校验真实 jobId/attemptNo/phase 才转跳；等待区支持18语系、移动端和减少动态效果，路由/关闭页预警未确认提交。前端 text-create 390秒单独期限，Gateway ≥360秒；不能以客户端长等待替代后端限时。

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


### 4.2.3 · POST `/api/v1/job/detail` · 公共任务详情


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


### 4.2.7 · POST `/api/v1/job/callback` · 公共内部启动授权及执行结果回调

**通道 D | application/json | 可信 Text workload → Workshop API**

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
| errorMessage | string | failed | 英文用户提示，1..512，无堆栈、密钥 |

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


**最小必要的正确性机制。** 所有来源共用一个 D 路由、一次原子 claim 和记账事务；无需新的 callback event 表。实际可信来源和 PG sourceType 匹配；单纯传对 UUID/摘要无法代替身份。不接受一 Text workload 对 image/video 任务的 claim 或 terminal；receipt recovery 同样按已分配对应来源键核验。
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
| global/text.max_starts & window_seconds | 统一 PG 持久分发频率防风暴 | 初始2/60s，可配置；预占包括失败前 BUSY |
| worker_max_active | Image 兼容已有 Worker 上限；Text callback 不以它作为 provider 业务容量（legacy Text 保持兼容旧限制直到切换） | Text Worker HTTP I/O 有界技术 semaphore，不长期占用连接，不绑定 Pod |
| execute_deadline/grant_window | 短分发&授权 | 15/45s，前者<后者 |
| reconcile_after/interval | 已授权无终态的异常对账 | 900/60s，告警并保持未知名额 |
| admission_open, provider_protocol | 新建/重试闸门及明确版本 | text 独立配置，默认 receipt_v23，联合联调后切 callback_v24 |

用户下修总量时不终止在途任务，不超发新任务；提升不代表 provider key 能力提升，必须经其验证。按 PG 当前时刻、同 global/source 锁计量并共享持久滚动窗口，即使 Image 与 Text 暂时不同协议也不分开统计。窗口扩大持久暂停并完整观察，否则不能恢复已删除的历史。已知 429/busy 只有在**未 grant**时才可以释放预占并退回；若 claim 已成功后 LLM 429，由 provider 内部有界退避/降载、真正停止后权威 failed，不重复调用生成。Image2CAD 的 per-Pod slot=1 不适用于 Text2CAD，不依据 worker 个数推断 API key 容量。

### 6.2 PG 设计：继续9张 domain 表

| 表 | 本次必要变化 |
|---|---|
| generation_jobs | 既有 source_type=text、input_payload、workspace/actor/幂等保持；不用新增 prompt 表 |
| job_execute_log | 复用 V2.4 dispatch_id/deadline、execution_id/claimed_at、callback_state/history、receipt_key、lease/fence、admitted/released |
| job_runtime_config | 复用 global/text 行、限额/窗口/回收配置；扩展 Image-only CHECK，使 text 可配置 provider_protocol 和 admission_open；不新增字段或表；text callback 已授权 compute 只用 global+source caps |
| assets | 既有 format=glb/zip，staging 与 pending_review/saved/discarded，六/七视图 manifest 兼容；Text V2.4 分配七图 |
| 其余五表 | 保持，不重构 unrelated 业务 |

不会重复建立 dispatch 表或 execution log 表，不用 Redis 当作权威。事务固定 global config → 目标 source config → job → current attempt → asset（只读取必要键）。旧 Text 内部 legacy provider 继续使用统一窗口/配置 gate；Text create 在 global→text config 锁下检查新建闸门，retry 先读取实际来源再锁该来源 config、锁 job 后重新确认来源及权限；已持久精确重放不受 gate，新的 INSERT 严格受 gate。Text Worker 检查 PG text.provider_protocol，不读取 Image protocol 作为自己的模式，只有确认切换后新增 Text V2.4 callback attempts；新 callback router 按可信来源识别，PG 再核对真实 task source，实例不得自报绕过。
幂等：browser create/ retry 原请求与稳定响应；dispatch revive/revoke CAS；claim 同实例重放；callback 事件 ledger 原子提交；终态与资产验收分离；已授权 unknown 或 receipt 缺失不能当作失败/释放。Worker lease 仅允许恢复执行记录处理，不能终止 provider 实际计算。过期**未授权** epoch 有界接管后撤销、重排不增加正式 attemptNo。既有后台清理不得触碰未知执行或活动依赖；Text prompt 在 PG，failed callback 不设媒体 input_expires_at，JobDetail 不返回 inputExpiresAt，Text phase 不可能是 uploading/upload_failed，不误删为视频文件。

### 6.3 Workshop Worker / Backend 异常
| 情景 | 正确处理 |
|---|---|
| Text/global 配额不足 | 不调用 provider，短 jitter 空闲轮询；释放后主动竞争 |
| 明确未受理 busy（包括 key 暂无容量） | 未授权 CAS 退回 queued，同 requestId/新 dispatchId；有界退避；窗口计数保留 |
| API key 请求 429/耗尽 | provider 内部处理/真实失败后 callback，已授权则 Workshop 不重复派发 |
| ACK 丢失 | PG grant 权威：未授权过窗口撤销，已授权保留 |
| 进程 crash、callback 失联 | 对账精确 receiptKey；存在有效标记走同一事务；缺失/损坏 unknown；禁止推断失败 |
| 真实 failed | 停止 provider 全部实际生成与未来写入、一次释放；保留 PG 输入，用户可明确重试 |
| 文件验证失败 | 真实终态 permit 已释放；DELIVERY_INVALID，不发布，按安全条件后清理 |
| 拒绝跨 source 或 stale | 可信来源 PG binding 拒绝；错误告警，不影响当前 attempt |
| 人工恢复 | 受限审计 runbook/CLI，receipt 优先，独立证明特定执行永不恢复计算/写入，操作留痕、同事务 CAS |

### 6.4 Text2CAD 同事实现清单
- 提供私网 POST /api/v1/generation/prompt-check，独立检查 I/O 并发与 API Key 配额；检验质量只返 passed/feedback，真实失败不可伪造通过。
- 提供约定私网 POST /api/v1/generation/execute，短时间响应，后台并发生成。不同 Pod 可同时处理多个 job；不得把每 Pod1 当成强制架构限制；但必须有本地 CPU/内存/临时空间及 provider API key 资源预算，不能无限启动线程。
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
| API | text-create 新增强制描述品质检查和固定 URDF；同请求收据优先、异步等待与失败关闭；统一来源 resolved gate、text callback transport 及 provider mode；PG migration 扩 scope checks，配置/adapter、manifest 格式匹配、prompt 安全与错误；复用真实 verify/receipt/GC；新增实际并发边界测试 |
| Frontend | Text create 请求保持 lowerCamelCase/既有路由；显示真实七 views；错误统一 Axios；不显示格式选择、单按钮检查并自动入队／原地建议、真实等待追逐机器人动画、联动关节编辑，无下载；旧六兼容 |
| Render | 继续使用 Stage1 可用 GLB/URDF ZIP+七视图用于用户编辑/导入/保存，Text 生成不依赖平台 Render；只在发现真实契约不一致时修复；第三阶段独立设计完整 Render API |

## 7. 迁移与联合验收（冻结前）
### 7.1 版本与切换
保留必要的 legacy Text provider adapter 与历史数据相容；旧设计由 Git 历史提供。新增品质检查使用独立的 HTTP 容量，但新 Text 提交同时要求 `TEXT_CAD_PROTOCOL=callback_v24` 与已配置真实私网 `TEXT_CAD_PROMPT_CHECK_URL`，确保固定 URDF ZIP 和七张真实 PNG；缺失任一门槛、checker 不可用或协议仍为 receipt_v23，拒绝新 Text 提交，不可跳过质量检查。原已受理精确收据／历史重试按既有协议保留。关闭/排空 Text admission 后协调新前端、API、Text2CAD 生成服务契约、Ingress 和 300/360/390 秒超时；待真实上游验收才开放。兼容二进制全部理解共享 PG 限流机制后，`TEXT_CAD_PROTOCOL=receipt_v23` 默认，`TEXT_CAD_URL` 配置私网固定 origin，只有上游契约联合验收后改 callback_v24。Text scope 独立通过 admission_open=false 停新创建/重试，现有队列依旧协议带正数 cap 排空；同锁确认无 queued/inflight/verify 后 max_active=0、停旧实例、切 PG protocol、部署 env 一致及等待持久 rate 窗口，最终恢复容量与入口。保持完整共享 PG 窗口历史，不清空、不因已完整统一计量的纯 Text 协议切换而阻塞 Image；仅 Text 记录不可证明完整时设置 Text 持久观察窗口，global 屏障仅在全域历史不完整、窗口扩大或首次 migration 时使用。禁止新旧协议同时处理同来源或直接用旧不懂窗口二进制回退。旧六图和旧 ZIP/GLB 继续真实可读；不伪造 iso；新生成 Text 必须七图。

### 7.2 必测矩阵
| 场景 | 验收 |
|---|---|
| Prompt Check pass/needs revision/异常/超时10–60s／300+s、并发同 requestId、权限变更 | 仅通过建立固定 URDF Job；没有虚假百分比、无 DB 连接／生成许可等候，原收据优先，失败不建任务；18语系／移动端／演示 |
| 多 Worker/多 Text Pod、每个可并行多个任务，配置为2/4/其他 | PG global+text active **从不超发**（合法降低上限仅 drain）；不按 pod=1 计数；同 worker 可处理多个 dispatch |
| Image legacy/callback 与 Text legacy/callback 混合 | 所有来源在同 PG global rate 窗口计数，source各独立，无双重执行 |
| provider preclaim BUSY / 429 / timeout、ACK 丢、重复 claim | 权威 PG claim、同 epoch、防重、保留未确认许可，不忙循环 |
| 已授权 LLM 429、工具失败、worker/provider 崩溃、强杀 | 非真实停止不得释放；receipt fallback 或审计恢复 |
| 中文/日文/英文 prompt，emoji（合法 Unicode astral）、组合附标、CR/LF/tab，32000边界，非法输入/重复 JSON | 两端 checksum一致、精确幂等、无代码执行/日志泄露 |
| GLB、URDF ZIP、有 mimic joint/GLB visual/STL collision、多关节 | 平台实际完整模型验证＋七图片、关节编辑与尺寸；错误 ZIP 和安全边界明确拒绝 |
| ZIP错格式、缺 mesh/多 URDF根/路径穿越/超限、bad SHA/重复key | 没有不完整资产、非法键不读取，真实停止许可只释放一次 |
| callback source spoof、浏览器直接访问、旧 attempt/跨队、其他来源 | 明确拒绝，不泄露模型/IP，不改变 PG state |
| PG/MinIO断线、receipt race、重放、一致性 | 写入一次、真实状态不倒退、幂等保存/废弃 |
| 用户 UI 保存/废弃，真实六七兼容，滚轮、失败重试 | 指定最新 attempt/实际可读视角，原任务不新增记录 |
| migration drain 和回滚，旧 text adapter | 默认 legacy，生产功能开关、切换原子、混合版本不超发 |
| 真 key/provider staging、容量+故障/强杀+外部安全验收 | 生成算法与资源实测、真实出图；未测不可宣称 PROD |

**V2.4 安全加固補充：** 公開 Workshop API 可選擇 `X-Expected-Workspace-Id`（canonical、非 nil、全小寫 UUID），僅在不提供 `X-Workspace-Id` 的隱式隊伍範圍使用；兩者並存／重複／非法為403，有效 UUID 與官方當前預設隊伍不一致（含無可用隊伍）為409，要求重新取得 access/context。此標頭只檢查，不授權、不切換隊伍。JSON body 以20秒總接收期限、公共16／私有 callback 4 個接收槽控制慢速／不完整請求，超時 HTTP408，容量滿 HTTP429；接收槽於實際 handler 執行前釋放，與生成任務或長 I/O 無關。新 Text/Image 交付的512×360、單幀8-bit RGB／RGBA PNG（每張 ≤8MiB）在任務驗收、已儲存 AI 資產檢視都採相同實際解碼規則：拒絕 APNG、CRC 不符及 IEND 後殘留內容；原本私有 Render 規範的嚴格 RGBA 不放寬。

## 整合實測補充（2026-12-24）

已在本機真 HTTP／PG／MinIO／Render 使用合成 Checker 完成 12 秒等待、品質不符與失敗不入列、實際逾時同 ID 重試、固定 URDF ZIP 與七圖驗收；完整 API Release Gate 290/290（零失敗／跳過）。真實 built Chromium 完成 10 秒檢查動畫、建議修正與遺失實際收據後安全重放。此證據不是正式生成上游、SSO 或 K8s 驗收，部署前仍須確認雙閘門、Ingress timeout 及容量。
