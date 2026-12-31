# Render Service 开发接口规范 · V2.4
2026-12-24 ｜ HTTP API v1 ｜ 平台联合开发契约候选（待十轮联合审查）

**结论：Render Service 是无状态私网 CPU/GPU 渲染能力，不是生成服务、Job Worker 或公共模型下载入口。** 输入是经过权限和完整性校验的 GLB/URDF 资产及当前场景参数，输出为受保护的 PNG/场景测量数据；编辑器由 Workshop API 持久化资产、实例、关节及权限。Image2CAD/Text2CAD 自行输出七视角生成结果，不调用本 Render 生成。本文完整定义 Render 私网 9 个 POST 和 Workshop 编辑 3 个 POST；资产导入、Robot Library 上传、模型管理/预览存储读取则在第四份通用平台 API 文档定义（本文说明它们调用的 Render 机制）。GET /health 是 K8s 私网探针而非业务 API。

## 0. V2.3 → V2.4 变更总览
| 项 | 既有已实现 V2.3/Stage1 | V2.4 设计方向 |
|---|---|---|
| 调用 | POST /api/render/v1/{action}，私網 HTTP | 无新公共几何暴露，严格分 action 的 request/response |
| 视角 | 6正交；Stage1 新 privacy route preview-views 七图 | 保留历史六和编辑器既有 iso 轨道；新增真实等角七图当前已通过本机试验，非模型生成 API |
| 画布 | VTK offscreen PNG，前景/背景层与 server selection | 准确区分 display proxy vs exact pick/measure；禁止假距离、过时图闪、几何泄露 |
| 面数 | 静态 display源1.5M/场景3M原始→1M展示；exact源1M/场景1.5M | 基于实测保留资源门槛、清楚解释同一场景 display/exact 差别，无未经验证升限 |
| 容量 | 进程 pinned 单 native thread，入站 semaphore，不用 PG Job 队列 | 保持同步 HTTP+有界拒绝与前端 coalesce；无 Job 排队表，资源与退出行为可监控 |
| 持久化 | Workshop API PG+MinIO，保存覆盖单逻辑 asset | Render 无用户状态，无对象存储 credentials；只返回私网衍生资产；用户无历史版本 UI |

## 1. 模块职责与公共规范
### 1.1 模块定位与职责
Workshop Browser：Canvas 2D 展示 PNG/图层、交互即时反馈（移动、旋转/缩放的预览过渡）、选中与关联显示；不持有任何真实 GLB/URDF、STL、mesh、顶点或 proxy GLB。
Workshop API：官网权限/队伍隔离、任务与资产 manifest、MinIO读取校验、加载规范场景及 pass-bytes private render，坐标/关节/尺寸验证，返回受保护结果；保存覆盖通过 PG CAS。
Render Service：接收受保护资产二进制和可信选项，验证/解析 GLB 或扩展 URDF/ZIP 依赖，计算 FK、变换、投影与 VTK offscreen raster；图像层与 cell picking/distance；不连接 PG 或主资产 MinIO、不储存用户会话；可选私网 derivative cache（默认关闭）使用独立 cache bucket/最小权限凭据，不得读主资产桶。Native 渲染固定线程，具有限额/预览锁。
### 1.2 HTTP、路径与调用通道

| 通道 | 调用关系 | Path | 身份 |
|---|---|---|---|
| R | Workshop API → Render Service | POST /api/render/v1/{action} | 私網固定 HTTPS origin；X-API-Key: <WORKSHOP_INTERNAL_API_KEY>；不透傳瀏覽器 token |
| C | Browser → Workshop API | POST /api/workbench/v1/editor/open、frame、save | 官網 Bearer＋workspace scope＋目前 canEdit=true；Proxy 注入，不由瀏覽器設定 |
| H | K8s readiness/liveness → Render | GET /health/live、/health/ready | 私网探针，禁止公共路由；仅此运维例外 |

C 的即時 editor/open、editor/frame、editor/save 統一要求目前 permissions.canEdit=true；未獲編輯權（非 Admin 全站或隊伍唯讀、隱式外隊 Admin 等）全部回 HTTP 200 code=403，不能透過 open/frame 取得即時渲染。僅已儲存七視角 asset/job preview 仍按 canRead 授權，不觸發即時渲染。

POST 所有業務參數在 body，R 與 C 拒絕 query string（HTTP400），無內部 key 作為路徑參數。R 的所有私網業務動作，Workshop API 使用固定 HTTPS Render origin 並注入 `X-API-Key: <WORKSHOP_INTERNAL_API_KEY>`；缺失、無效、重複密鑰回 HTTP 401。內部業務 API 一律使用 HTTP header `X-API-Key`，不使用 WORKER_TOKEN／服務 Bearer，也不以來源 IP/CIDR 作為應用認證。環境變數 `WORKSHOP_ENV=production`（預設）時，密鑰須符合 ASCII `[A-Za-z0-9_-]{32,512}`，正式環境僅有兩個互不相同的值：WORKSHOP_INTERNAL_API_KEY（私網服務共用）與 IMAGE_CAD_BROWSER_API_KEY（公開 A-only）。只有明確 WORKSHOP_ENV=development 才各自允許專屬測試值 test-internal、test-browser 或強密鑰；禁止互換或使用其他弱值。正式密鑰由 Vault 同步的 Kubernetes Secret 或核准的秘密注入機制提供，僅以 secretKeyRef 等引用；不寫入 YAML、公開環境配置、瀏覽器、URL 或日誌。HTTP TLS、固定 Origin、精確路由、NetworkPolicy 與官網身份驗證保持不變。密鑰輪換須在受控維護窗口暫停新任務、排空與協調雙端同時更新後恢復，不聲稱支援雙密鑰重疊。健康探針維持私網、不要求業務密鑰。

不得公開 R/H 任何路由；C 維持官網 Bearer＋已授權 workspace，Admin 可以按有效隊伍授權編輯、不能代報名。在 Render/MinIO 外部讀寫後再次驗證身份及當前 revision，禁止將已撤銷權限或過時 frame 當成新結果。

| 项目 | 当前值/约束 |
|---|---|
| 每资产上传 | ≤32 MiB （用户 20–40 M 模型可能超限；不自动放宽） |
| 每场景文件合计 | ≤64 MiB；完整 multipart≤68 MiB；options≤256 KiB |
| 资产 alias / 节点 | ≤24 parts，≤24实例 |
| exact GLB 单源/场景 | 1,000,000 / 1,500,000 triangle instances；原始几何精确 pick/measure/export |
| display GLB 单源/场景原始 | 1,500,000 / 3,000,000；最终显示 triangle instances≤1,000,000；>1M静态源目标≤750k |
| 纹理 | 场景 decoded pixel 实际上限 32,000,000（重复实例计入） |
| URDF | 原始扩展URDF/ZIP/未加密不分卷7z≤32MiB，≤256条目/展开≤64MiB，唯一扩展URDF；本地依赖 STL/OBJ/DAE/PLY/内嵌GLB 等依据实际loader支持，无路径逃逸/外部资源；关节FK；默认 native links 不降面；实验动态link LOD仍关闭 |
| 预览图片 | 固定512×360，透明 RGBA PNG，6/7 views；总 JSON response≤8 MiB |
| editor frame | viewport（默认1000×700，64..1600/轴，≤700,000 pixels）；总 JSON response≤12 MiB；最多 image+background+layer |
| inspect/rig | JSON response≤43 MiB / 8 MiB，inspect optional proxy 私网 |
| 计算上限 | WORKER_MAX_INFLIGHT 默认1（1..16是admission排队而非16并行native compute）；固定一个 pinned native executor thread，preview-six/-views 共用单预览 slot；额外请求 HTTP503 Retry-After:1。PROD固定1直到实际测试资源预算支持提升。 |
| HTTP timeouts | body30s；API HTTPX connect3s/pool3s/read/write45s阶段/不活动超时，不是整体native硬截止。从API获取render I/O slot及读取MinIO之前即建立单调整体deadline，所有等待/读取、connect/pool/read/write、退避sleep及第二次完整性重送共享剩余预算，慢trickle不能刷新总时限。响应send deadline独立执行。初始部署建议slot等待3s、body30s、API逻辑frame/preview预算60s、较大save的单次R调用预算90s（均为配置建议须实测P99，不是已达SLA）；deadline后停止新retry、丢弃过时result、native及尚运行hash线程仍保持各自资源许可直到实际结束。私网固定HTTPS origin、显式信任CA、HTTPX trust_env=False及禁止redirect，不继承环境proxy。 |

Render 是同步即时操作，不为每次拖动创建 PG Job/Worker 队列。平台只在需要 authoritative frame/measure 等时调用；用户移动合并最新帧，非必要中间帧丢弃，禁止仅因 UI cancellation 就释放后台还在执行的 native resource。服务进程 compute bounded capacity 在 compute 真实结束/排队 future 被确认取消才释放。body timeout仅包围解析，native/cache/compute自身TimeoutError不得误报HTTP408 body timeout或asset-integrity信号；post-submit故障返503/502。取消时仍运行的hash线程必须持输入缓冲/slot直至真实完成（或取消安全的同步/分块hash）。HTTP ingress/egress并行/响应缓冲另有独立总量与有界send deadline直到body发送/断开，防止native完成释放后慢读者积压12/43MiB结果；Workshop API在MinIO下载/解析前先持本地有界render I/O slot，直到返回/取消且相关I/O真正完成再释放。无新增PG队列；端到端慢读、并行上传、断线、取消后native仍运行及preview slot实际验收。
### 1.6 当前性能基线与资源建议（已测但非生产承诺）

Render repo docs/verification/baseline-four-pod-capacity-20261223.md：Linux llvmpipe 4 replicas 每个1CPU/1GiB/inflight1，2 distinct dense源原始1,996,570 faces，display 999,998。1 RPS 60s，60/60 OK, p50/p95 1165/1509ms；2 RPS 90s，152/180 OK，28个受控503，p50/p95 1634/2664ms；无 OOM，真实短测而非长期 SLA。单 1CPU/1GiB cold 约7–9s，缓存命中改善。来源超32 MiB 的 38.9MiB合成纹理GLB被正常拒绝；仅诊断临时48MiB允许有结果，不作为正式扩限依据。Stage1 真七视图 Linux Docker1CPU/2GiB 158 tests；混合 GLB/URDF，旧轴向6图字节相同，真实新 iso 512×360，关节姿态变化可见；不是七图 dense throughput 压测。公司实际 Pod 资源、node contention、GPU driver 与官方模型须另测。

最新 2GiB 實測（2026-12-24，4 replica × 1CPU/2GiB）：兩個密集 GLB 1 RPS 60/60、p95 1460ms；2 RPS 167/180、p95 2256ms，最高 cgroup 峰值 1167.3MiB。混合真實廠商 URDF＋合成機台 GLB：0.5/1/2 RPS 分別 18/20、23/40、26/80 成功，其他為受控 busy。增加 RAM 提供餘裕但不證明速度提升；CPU 與 cold scope 仍是瓶頸，不放寬現行 exact 1M/場景 1.5M 與 display 3M→1M 面數上限。主機 GPU 未用於此回合；正式 Fab、目標 K8s 仍須壓測。完整數據見 Render repo docs/verification/render-2g-capacity-20261224.md。
估算 RPS = 75组×同时活跃比例×每组活跃编辑人员×每人权威渲染请求/s（合并后）。如 2%×1×0.5=0.75 RPS；5%×1×0.5=1.875 RPS；实测1RPS无拒绝，2RPS不足。容量公式：实可用总核数×目标CPU利用率/平均每成功请求core·sec，1RPS场景实测1.186 core·s/成功，4核×0.6/1.186≈2.02理论，0.4 request核理论0.20；端到端实测仅1RPS无拒绝，不能用理论替代实测。推荐单Pod1CPU request与≥1GiB且inflight1，dense场景可评估2GiB；增inflight至16时仅68MiB×16≈1.06GiB原始body，32M RGBA解码单副本≥122MiB，另有spool/VTK/cache；必须计算和测量 base runtime + admitted raw/parsed buffers + native/PNG峰值 + bounded cache + headroom，增加inflight前必须有独立总admitted bytes/spool预算，申请实测更高 guaranteed CPU 而非只增 limit；不得把四个 limit=1CPU当成总保证4CPU。记实际 cgroup CPU usage delta、memory.peak、process peak RSS、spool peak和图像质量。
### 1.7 坐标、真实 URDF FK 与量测
GLB Y-up（+X右、+Y上、+Z前）、URDF ROS Z-up 映射(x,y,z)→(x,z,-y)，只做一次。内部 mesh m，API按 mm；Euler XYZ 使用 degrees，Render转 radians 后计算 4×4 齐次矩阵。URDF links描述几何与父子参考系，joint origin xyz/rpy、axis、limit及 mimic；支持 fixed/revolute/continuous/prismatic。URDF rig controls、jointPreset、C/R joints 的 wire 数值均为原生 SI：revolute/continuous 用 rad，prismatic 用 m；前端 JointControl 仅显示原生参数 deg/mm 并作双向换算，不把未校准的slider原始m→mm冒充实际校准后的行程；实际位移由FK/world及scale决定。尺寸 metadata 中 baseDimensionsMm 为原模型中性基准；dimensionsMm 是该资产校准的基准目标，而非任意pose时的 world AABB。姿态可见 bounds 单独报告；保存→重开→保存按同一未校准baseline计算scale，不累乘既有scale。mimic按 multiplier/offset约束，不能随意作为独立 slider。FK: T_world(child)=T_world(parent)·T_origin·T_motion(q)；装配附件 T_world= T_parent · T_link · T_local（局部 pose），父子无环必须真实 parent link。现有编辑器C对可动URDF只允许等比尺寸校准（不悄然扩大生产API）；R原生几何层的非等比缩放算法为底层能力与独立验证范围，非C正式支持承诺。R算法遵循根中性姿态基准：对 joint origin/运动的平移向量 t 用其原生中性正交基 R，t'=Rᵀdiag(scale)Rt；视觉几何应用相同基准的非等比变换。但关节/挂接 frame 的旋转矩阵本身不加缩放/剪切，仍为正交基；子模型跟随已校准 link 位置和方向，其自身scale/局部pose独立，不重复施加父scale。对于prismatic，wire q 为原生SI参数，校准后的实际位移由FK和scale计算，可与原生数值不同；真实量测以最终world几何为准。localRight/localUp仅在确认正交旋转基时用 Rᵀ；不把任意仿射矩阵的转置当逆。增加非等比+旋转父link、prismatic+mimic及附件方向数值测试。
量测：正交相机和画布归一化点 (x,y) ∈[0,1]，先校验归一化点∈[0,1]，再映射有效 VTK 像素 `px=min(W−1,floor(x·W)); py=H−1−min(H−1,floor(y·H))`；前端必须从实际 PNG 的内容矩形（排除 letterbox/工具栏，CSS/DPR只换算一次）取得坐标；vtkCellPicker在当前 exact scene 的 frontmost cell求交，选中 id/link；两点欧氏距离 `sqrt((x2-x1)^2+...)*1000` mm，四舍五入3位。点不命中逻辑422，两点都命中才返回距离。不能从简化 proxy 或 Canvas像素偏移反推真实长度。降面预览 approximate=true 时，即便同一相机且exact几何未超预算，代理表面/边缘/遮挡与原始表面可能不同；UI明确提示，精准选择/量测须在新鲜exact显示下进行（在exact上限内复用同frame路由关闭proxy；超预算明确拒绝并提示隔离模型），不能把proxy屏幕点声称为同一原始三角面。Front-end线和距离标签为2D overlay，server distance authority，必须精确使用显示帧返回的实际 camera span（非零）和 center、view/orbit azimuth/elevation，及同一 scene/revision/frameSeq；不得把初始 auto span=0 传给 exact picker，因为 proxy bounds 与 exact bounds 可能不同。未持有有效当前权威相机、已经修改 scene/camera 或 frame陈旧时不得量测，先请求新的显示帧。旧直接R调用以auto span=0发pick/measure明确业务422而非猜测相机，FE必须等待最新权威frame回包后才允许精确交互；添加旧请求及边缘端点测试。

## 2. 完整状态与渲染技术链路
### 2.1 编辑器调用时序

```mermaid
sequenceDiagram
 participant F as Browser Canvas2D
 participant A as Workshop API
 participant P as PG
 participant M as MinIO
 participant R as Render Service
 F->>A: POST editor/open (assetId)
 A->>P: verify workspace, revision and manifest
 A->>M: GET exact verified source bytes
 A->>R: rig / preview-six if metadata missing
 R-->>A: dimensions + rig / display stats
 A-->>F: scene, source metadata (no mesh)
 F->>F: user drag/rotate/zoom, transient canvas transform
 F->>A: POST editor/frame (scene, frameSeq)
 A->>P: source and pin authorization/revision
 A->>M: verified assets, deduplicate aliases
 A->>R: POST frame (multipart exact assets and opts)
 R->>R: validate, native resolve； display LOD or exact pick
 R-->>A: PNG/layers or exact measurement
 A->>P: final authorization/revision check
 A-->>F: frameSeq + protected raster/measurement
 F->>F: accept latest response； draw blue overlay and distance
 F->>A: POST editor/save (requestId,expectedRevision,scene)
 A->>R: preview-views + exact optional export if safe
 A->>M: candidate immutable complete manifest/pins
 A->>P: CAS current revision/asset pointer
 A-->>F: id, revision
```

### 2.2 Server authority / display proxy pipeline
```mermaid
flowchart TD
 I[Private multipart: options + verified bytes] --> V[Admission, body/part/SHA, strict format]
 V --> B[Preflight triangle/texture/ZIP budgets]
 B --> C{frame/preview display only?}
 C -->|display| D[Static budget allocation and bounded cached LOD]
 C -->|exact pick/measure/export| E[Exact source & instance budget]
 D --> F[URDF native FK; original bounds / resolved transforms]
 E --> F
 F --> G[VTK per-thread OpenGL offscreen]
 G --> H{result}
 H -->|ordinary| PNG[Native PNG+camera+optional layer]
 H -->|pick or measure| P[frontmost actual cell / exact mm]
 H -->|export| X[private GLB only]
 PNG --> API[Workshop validation and final access check]
 P --> API
 X --> API
 API --> UI[Canvas2D protected image and numeric geometry metadata]
```
Display LOD 不降低存储源、不更改权威几何，按每个完整可见场景计算；同一个 GLB 多实例复用解码但按每实例计费。预算先计算每个源 faces C_i、实例数 n_i、可见面积/比例 salience w_i，原始总数 ΣC_i·n_i。Native URDF 默认保留原始 links；静态预算在剩余 target 中分配，以源原 size/显著性与重复数约束，避免大量重复导致超限。单个 >1M GLB 目标≤750k；最小缩减 floor=min(原 ceiling,max(4096,ceil(0.1×ceiling)))，多不同缩减预算采用32,768 bins 稳定 cache，最终实际总 faces≤1M。VTK DecimatePro/拓扑与边界保护、纹理降采样，质量门槛 AABB 与采样表面漂移≤0.5%原对角线（非全局 Hausdorff 保证）。不满足则显式422，不偷偷放大预算。原版 bounds 使用原 mesh-local AABB corners与真实 transform，防止 proxy 引起视角跳动；复杂转动下 AABB 角点为包围盒估计，并不是每个真实顶点精确 extrema，尺寸校准/精密量测不能使用估计来假装 CAD 精度。原模型保留，若用户确实执行尺寸保存，按实际规则替换逻辑资产，非每次预览自动降面存新模型。
### 2.3 Canvas 2D 与防闪回
Render 每次返回同一相机下整景 PNG；若 selected 且可见，额外 background（隐藏所选实例）和 layer（仅所选实例），前端使用 Canvas2D 合成。拖移/旋转预览是基于图层的临时变换，不宣称真实遮挡或精确3D；提交最新姿态后服务端最终图像覆盖。客户端 monotonic frameSeq＋独立 editor epoch（路由/挂载/队伍/当前draft生命周期）＋当前 scene/camera hash/选中状态：仅在仍对应当前epoch且最新请求，以及PNG真正完成decode时再次检查仍有效才应用response；换页/换队伍/reset取消旧请求、等待中的retry及迟到decode，旧frameSeq即使数值相同也不能重画另个workbench；中间旧图层不得复位拖移位置。两点measure必须来自同一当前有效 exact raster/scene/camera/asset revision/epoch；相机/模型pose/选择/输入资产变更使pending首点及已完成overlay失效并重新取帧，等价刷新不改变场景则保留蓝线+距离标签。exact容量不足仍可普通预览、列表/树形选择、移动/旋转/组装、隔离较少模型再精确量测，不能陷入循环精确重试或把用户锁死。图像 base64 解码后及时释放 object URLs；未加载、失败、超时显示明确提示，不展示虚假结果；临时 UI 不回传/缓存 GLB。浏览器应 coalesce、debounce、最多1个权威 frame请求在途，保留最新待发送请求；CPU资源有限时 backpressure 提示选择小场景。
### 2.4 持久化、安全与故障边界
Render 不拥有 存储、权限、任务队列，不接受主资产 MinIO URL/secret；可选共享 proxy cache 只由部署配置独立的私有 cache 身份；Workshop 从 PG manifest 明确授权、按 bucket/key/sha/bytes/type读取、校验后用私网 multipart。来源 revision/assembly pin 必须保留；保存组合为目标assembly物化自身完整确定的source asset/revision/instance绑定与保留原始依赖bytes（独立 immutable dependency pins），不能只保留指向另一可变组装的pin链；保存组合记录实例和原模型依赖，不把简化模型作为权威；导出/预览仅内部；私网 derived merged GLB 可用性独立，不得替代完整 assembly_json。新建 ASSEMBLY- 或单体 SINGLE- 保存覆盖，同逻辑资产 + expectedRevision，候选整套先写/核验（asset_write_ops的fence/lease、完整对象manifest）→最终PG内锁目标和真实来源（统一lock_names→按ID排序的assets→library等顺序、禁止锁内网络I/O），重查权限、当前source revision/manifest/pin可用性和target仍editable/kind匹配/未published；授权数据或未固定source发生变化则409而非继续旧snapshot→PG CAS原子切换→仅确认候选已完整且CAS提交，或确认失败/lease已到期且一小时retirement窗口届满，再复核active references清理；未知DB commit或用户disconnect不可直接删除。旧对象仅在所有已保存assembly依赖、当前asset、活跃save候选均不引用且过安全期后回收；来源被覆盖/软删后已合法保存的assembly仍可通过自身pin重开，来源列表仍保持删除不可见；测试两Pod保存与来源软删/GC竞态、来源overwrite后重开；失败仍见原完整 manifest。非连续网络响应不可依据浏览器超时判断保存失败或重发新 requestId。涉及精密模型 GLB 裁切/实体挖孔属于独立功能分支，不纳入本契约正式动作，URDF不编辑拓扑。碰撞检测/IK/物理控制也非现有渲染能力，不伪装支持。

## 3. Render Service：9 个私网 POST + 1 个运维 probe

| ID | Path | 输入 | 成功 |
|---|---|---|---|
| 3.2.1 | /api/render/v1/inspect | multipart options + 一 GLB | dimensions，私网 optional interaction proxy |
| 3.2.2 | /api/render/v1/resize | multipart options + 单 GLB | raw GLB |
| 3.2.3 | /api/render/v1/rig | multipart file URDF/ZIP/7z | links, controls |
| 3.2.4 | /api/render/v1/urdf | multipart file URDF/ZIP/7z | raw GLB；默认姿态导出 |
| 3.2.5 | /api/render/v1/frame | multipart options + N assets | PNG/camera/layers，或精确 distance |
| 3.2.6 | /api/render/v1/preview-six | multipart options + N assets | 6 个 PNG base64 |
| 3.2.7 | /api/render/v1/preview-views | multipart options + N assets | 7 个 PNG base64 |
| 3.2.8 | /api/render/v1/export | multipart options + N assets | raw GLB（精确） |
| 3.2.9 | /api/render/v1/demo | application/json | raw GLB（LOCAL_DEMO=1才启用） |
| H | GET /health/live、/health/ready | 无 | ready/backend；不对浏览器开放 |



每个 multipart 的 options JSON 和文件 part 名组合作为整体契约。示例中的 `@asset.glb` 表示实际分段二进制，不是字符串文件路径；PNG base64 在示意 JSON 用 `<PNG>` 代替，不是有效图片 payload，验收使用真实产物。private path action 不由浏览器指定，Backend 固定映射。任何 JSON 结果必须 code/message/data，不允许直接含 debug/stack/paths，raw GLB 只用于内部处理。

### 3.2.1 · POST `/api/render/v1/inspect` · 单静态模型尺寸

**R | multipart/form-data | X-API-Key: <WORKSHOP_INTERNAL_API_KEY>**

| 字段 | 必填 | 类型与规则 |
|---|---|---|
| options | 是 | JSON 对象，仅可选 interactionProxy:boolean，默认false |
| 单一 alias part | 是 | 完整 GLB≤32MiB、按精确源三角面1M及纹理限制 |

示例 options (part asset=@station.glb)：
```json
{"interactionProxy":false}
```
成功 data：
```json
{"code":0,"message":"OK","data":{"dimensions":[1000.0,1800.0,800.0]}}
```
dimensions 是原静态模型在其坐标系的 extents mm，四位小数。可选 interactionProxy 生成私网 GLB base64（proxy, originalFaces, proxyFaces 三项全有或全无），只有较小且通过原bounds校验时返回；不作定位/量测权威，**绝不可由 Workspace API 转发给浏览器**。可不返回 optional proxy（未减少或无效），不是错误。正式 C 编辑器 display 使用 preview/frame server-render，不需要这个私有 proxy。失败例 HTTP200 code422 Invalid model/triangle budget；错误消息按实际 render 统一英语映射。
### 3.2.2 · POST `/api/render/v1/resize` · 单静态模型几何尺寸调整

| 字段 | 必填 | 类型与规则 |
|---|---|---|
| options | 是 | {dimensions:[x,y,z]}，每值 finite .01..100000 mm |
| 单一 GLB part | 是 | exact 资产；无其它 node/rig/scene |

```json
{"dimensions":[1000,1800,800]}
```
成功 HTTP200 model/gltf-binary、完整≤32MiB GLB，normalized world extents 与目标一致（测试数值容差，grounded Y pivot），只返回私有 API，用户原记录由 save 工作流原子覆盖。无其它输出字段；失败 HTTP200 JSON code422（非法尺寸、退化模型、精确 budget），不会修改源。
### 3.2.3 · POST `/api/render/v1/rig` · URDF 关节结构

**R | multipart | 仅 file part，一个扩展 URDF 或标准 ZIP/完整未加密7z（Render原生7z在内部安全规范化，无需API先转码；Text生成交付仍特定ZIP）**，无 options。
成功 data：links string[]，controls[]（可驱动、非 mimic 独立 slider），每个 name、type=revolute/continuous/prismatic、lower/upper/default 均 SI rad 或 m；continuous 初始 [-π,π] 且受 mimic 合法范围。fixed/锁定关节无 slider。

```json
{"code":0,"message":"OK","data":{"links":["base_link","jaw_link"],"controls":[{"name":"jaw_joint","type":"prismatic","lower":0,"upper":0.03,"default":0}]}}
```
若多关节无独立控制，controls 可空，links 必须真实非空。拒绝多根、循环、未知依赖/URDF joint type、非法范围/mimic、恶意压缩包。失败 code422 "URDF — ...安全英文错误"；不泄露任意 host 路径。
### 3.2.4 · POST `/api/render/v1/urdf` · Native URDF 转静态 GLB

multipart仅一个 file（同 rig，扩展URDF/ZIP/完整未加密7z），默认合法姿态的真实 GLB（内部使用；需要可动关节时仍保存原URDF档案及依赖）。成功 raw GLB≤32MiB。转换不包含实时关节控制，不能替代用户资产原文件。失败 JSON，无外部资源下载。
### 3.2.5 · POST `/api/render/v1/frame` · 权威画布帧及精确 pick/measure

**R | multipart options+同 scene asset aliases，action 对应允许字段集合；inspect/resize 在任何 native decode 之前确认恰好一个GLB part**

| 字段 | 必填 | 类型与说明 |
|---|---|---|
| options.nodes | 是 | Node[]，1..24 |
| options.rigs | 否 | 原始扩展URDF/ZIP/7z alias[]，unique，默认[] |
| options.view | 是 | front/back/left/right/top/bottom/iso/orbit |
| options.azimuth/elevation | orbit 是 | deg；azimuth±360000，elevation ±89.99 |
| options.viewport | 否 | [width,height] 两个整数；64..1600/轴，乘积≤700000，默认[1000,700]；与精确 pick/measure 一起重放 |
| options.span/center | 否 | span=0自动，或 .01..10M mm；center xyz有限±1e7 mm，非零span需要center |
| options.selected | 否 | node.id 或"" |
| options.points | 否 | 0、1或2点，normalized [x,y]每值0..1 |
| options.interactionProxy | 否 | display-only true；pick/measure必须false或省略 |
| options.cacheScope | 否 | 由可信 API 传入实际非nil UUID workspace ID；仅 interactionProxy=true 时可用。非法值不缓存且新严格路径422，不让用户自报；标准库上传无 workspace 时省略可选 scope，不伪造 UUID |

请求示例 options（part bed=@bed.glb, arm=@arm.zip）：
```json
{"nodes":[{"id":"bed","asset":"bed","position":[0,0,0],"rotation":[0,0,0]},{"id":"arm1","asset":"arm","position":[900,0,200],"rotation":[0,0,0],"joints":{"shoulder":0.2}}],"rigs":["arm"],"view":"iso","span":0,"selected":"arm1","interactionProxy":true,"cacheScope":"d16091e1-d7f9-4a12-b23d-10fe265fdab0"}
```
成功 data 分型：
| 字段 | 条件 | 类型 |
|---|---|---|
| image | 0或1点成功 | 按请求 viewport 尺寸的 PNG base64 |
| view/azimuth/elevation/span/center/right/up | 同上 | 真实相机；span/center mm；right/up单位方向；角度deg |
| selected | 同上 | 真实 node ID 或"" |
| linkId | 单点命中rig | 实际 link ID |
| background/layer | selected 可见 | 同尺寸双 PNG，背景不含选中，layer仅所选 |
| localRight/localUp | 所选附属 parent link | 对应向量，parent 局部系 |
| approximate/originalTriangles/renderedTriangles | display-only | 三项必须同时有；0<rendered≤min(original,1M)，original≤3M，approximate==(rendered<original) |
| distance | 两点都命中 | 真实欧氏距离mm，>=0，精确3位，不能包含 PNG/LOD |

普通帧示意 data（PNG略去）：
```json
{"code":0,"message":"OK","data":{"view":"front","azimuth":0,"elevation":0,"image":"<PNG>","span":2300,"center":[0,550,0],"right":[1,0,0],"up":[0,1,0],"selected":"","approximate":false,"originalTriangles":12000,"renderedTriangles":12000}}
```
两点量测 exact scene 同 options，去掉 interactionProxy/cacheScope，回放前一次实际显示camera（span>0、center、view/必要orbit角度），points=[[0.2,0.5],[0.6,0.5]]。成功：
```json
{"code":0,"message":"OK","data":{"distance":142.857}}
```
单点 no surface 为 code422 No surface，Workshop 转为 hit:null；双点任一未命中明确失败，请重新选择；无假距离。display与 exact使用同一用户 pose/camera；预算不足明确422并提示缩小场景，而非用低面代理代替精确量测。
### 3.2.6 · POST `/api/render/v1/preview-six` · 旧六向预览
multipart options nodes/rigs/interactionProxy/cacheScope，完整资产 alias。legacy preview-six 为兼容旧调用接受既有合法 common camera/view字段但忽略（旧caller/tests传view/center/span/selected/空 points=[]；view=orbit 仍需有限 azimuth+elevation，非零span仍需center，selected若非空仍需真实scene ID；不接受非空 points），不可用于实际 pick/measure；新 preview-views 严格仅nodes/rigs/interactionProxy/cacheScope（cacheScope仅proxy=true）。六正交相同中心/尺度 framing，返回 `data.views` fixed keys front/back/left/right/top/bottom；每值512×360 RGBA PNG base64。display flags true 时额外4项 approx/original/rendered/dimensionsMm；其余保持六旧兼容，包括 byte-identical axes。
### 3.2.7 · POST `/api/render/v1/preview-views` · 七向

> **2026-12-25 Robot Library 預覽品質修正**：只有私有 `POST /api/render/v1/preview-views` 接受選用布林欄位 `catalogQuality`。true 時僅允許一個 node，Catalog 產出七張 768×540 RGBA PNG，每張先以 1536×1080 渲染並抗鋸齒縮小；超出 7 MiB base64 集合門檻時整組降至 512×360，仍保留抗鋸齒且 8 MiB JSON 上限不變。舊版七向、六向、Image2CAD/Text2CAD 產出尺寸皆維持 512×360；編輯互動以 viewport 協商（預設 1000×700）。既有 Catalog 512×360 圖可以讀取，不會自動重建；部署時 Render 先於 API 更新。

请求与 preview-six 相同；views增加且仅增加 `iso`，正交 (+1,+1,+1)/√3 等角相机，投影 Y-up=(-1,2,-1)/√6，right=(1,0,-1)/√2；前六与旧 route 相同，历史6模型不伪造 iso。编辑画布 iso preset 当前 (1,0.7,1.4) 不擅自改为等角。成功示意：
```json
{"code":0,"message":"OK","data":{"views":{"front":"<PNG>","back":"<PNG>","left":"<PNG>","right":"<PNG>","top":"<PNG>","bottom":"<PNG>","iso":"<PNG>"},"approximate":false,"originalTriangles":12000,"renderedTriangles":12000,"dimensionsMm":[1000,1800,800]}}
```
同一总8MiB JSON上限，两端验证7/6 exact keys、完整PNG及实际尺寸；仅新导入/编辑存储 path 采用7，实际已存6通过 availableViews继续读取。批量生成模型七图由生成 provider 完成，不跨用本 API。
### 3.2.8 · POST `/api/render/v1/export` · 精确组装静态结果
multipart options nodes/rigs；禁止 display LOD、interactionProxy/pick/camera/selection；遵守 exact 源/场景预算，返回私网 raw GLB≤32MiB。导出为静态当下姿态；不声称保留 URDF 可动关节。组合 authoritative assembly_json+pin仍存，export derived 可选，在预算不满足时不会造成虚假几何保存。
### 3.2.9 · POST `/api/render/v1/demo` · 本机开发专用接口
JSON `{"name":"chamber"}` 或 arm/block，只有 LOCAL_DEMO=1；正式服务禁用（404）。返回私网 GLB fixture，前端正式 demo 动画只能使用保护图或内嵌静态示意，禁止下载样例。
### H · GET /health/live、/health/ready
仅私网 Kubernetes probe。ready/后端字符串实际由 runtime VTK warmup 决定，而非假成功。HTTP200 {code:0,message:"OK",data:{ready:true,backend:"cpu"}} 示意 backend 具体实际名称；未就绪 HTTP503，api gateway 不能向公网上开放该路径。

## 4. Workshop Backend：3个编辑器接口

C 只允许官网授权队伍/角色，所有路径 POST、application/json、统一 envelope。Robot Library 导入/用户导入/资产预览及 metadata CRUD 由第四份平台 API 文档主定义；本节只列编辑器会直接引发 Render 的入口。不提供浏览器 GLB/URDF download route。

| ID | Path | 功能 |
|---|---|---|
| 4.2.1 | /api/workbench/v1/editor/open | 打开自己队伍模型/组装、源 metadata/pins |
| 4.2.2 | /api/workbench/v1/editor/frame | 绘制/选中/量测共享 authoritative frame |
| 4.2.3 | /api/workbench/v1/editor/save | 保存覆盖或新建 assembly |

### 4.2.1 · POST `/api/workbench/v1/editor/open` · 打开模型

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| assetId | UUID | 是 | workspace 已保存的模型或组装 |
| source | workspace/library | 否 | 默认workspace；library直接打开拒绝403，标准库应从选择模型加入场景 |

请求示例：
```json
{"assetId":"d16091e1-d7f9-4a12-b23d-10fe265fdab0","source":"workspace"}
```
成功 data：`{asset:AssetMetadata,scene:Scene,sources:SourceMetadata[],editable:boolean}`。asset 包含 id/kind/source/name/format/revision/availableViews/calibrated/locked/editable/createdAt/updatedAt；动态 metadata包含 dimensionsMm、links/controls/jointPreset、display triangle stats（适用才有）。单体 scene.instances恰好一项、原始姿态0，使用实际默认 joint preset；组装解析 authority JSON，逐个绑定历史分配的 pins，不能偷偷使用不同 revision；sources数组与scene.instances顺序稳定、逐项1:1，不能仅按assetId索引共享ID的不同pins；baseDimensionsMm只在可信未校准基准可得时随元数据提供，不伪造历史基准。sources是每个实例可供编辑的受保护元数据，不暴露 raw/storage key；SourceMeta.kind=single，只能引用实际单体GLB/URDF/ZIP/7z，不能把嵌套assembly当 material source。历史pin的instance.name为空时允许 SourceMeta.name 为空（AssetMeta模型名仍非空），FE可用真实已有标签回退，不伪造来源名、revision或availableViews。已存6图实际可读，不补假图。若源缺 metadata，API 内部调用 rig/preview-six 仅为建立 metadata，并验证返回真实状态；保存用7图当前配置。读完后 fresh identity+revision复验。失败：403 scope/库打开、404不存在/删除、409模型已变化、502无效持久化/渲染结果。新建工作台画布默认空，前端无需此接口构造空 scene，第一项加入后才 render。
### 4.2.2 · POST `/api/workbench/v1/editor/frame` · 场景画布 / 精确选中 / 量测

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| draftId/draftRevision | UUID/int | 条件 | 持久模型或组装编辑当前 revision；二者必须都无/null或都为非null合法值 |
| frameSeq | int | 是 | 0..2^53−1，客户端请求序号 |
| viewport | [width,height] | 否 | 浏览器实际画布 CSS 像素按比例缩小至预算，64..1600/轴，乘积≤700000；默认[1000,700]；API 原样传 R，pick/measure 重放收到的 frame viewport |
| scene | Scene | 是 | 1..24 instance，空画布前端本地显示 |
| view | view | 否 | 默认 iso，含 orbit |
| azimuth/elevation | number | 否 | 默认0，±360/±89.99 deg |
| spanMm | number | 否 | 默认0自动，或 .01..10,000,000 |
| centerMm | [x,y,z] | 否 | 默认0；每值±10,000,000 mm（与R一致） |
| selected | string/null | 否 | 当前 scene instance ID |
| points | array 0..2 normalized | 否 | 默认[]；1点pick，2点measure |
| interactive | boolean | 否 | 默认false，兼容提示，不作为权限或精度开关 |
| exactDisplay | boolean | 否 | 默认false，仅0点frame可选；用于降面显示后精确选择/量测的显式原始几何权威帧。true走exact R frame、不用LOD；超预算422，提示缩小场景。 |

请求：
```json
{
 "frameSeq":42,"scene":{"schemaVersion":1,"instances":[{"id":"arm1","assetId":"d16091e1-d7f9-4a12-b23d-10fe265fdab0","assetRevision":3,"positionMm":[900,0,200],"rotationDeg":[0,0,0],"joints":{"shoulder":0.2}}]},
 "view":"iso","spanMm":0,"selected":"arm1","points":[]
}
```
画布尺寸由布局而非图片决定，ResizeObserver 跟踪侧栏、视窗、全屏变化；相机 span 是纵向毫米范围，自动取景覆盖横纵边界，显式相机重放保留原 span、center、方向。DPR 不改变几何单位；达到原 700k 像素预算仅按原比例缩采样，不用 cover/stretch。对新 viewport 取消过时渲染、精确点选和量测锚点；旧图只以 contain 过渡，禁止用旧图发新点选。七视角图库及裁切固定投影不受影响。部署顺序 Render → API → FE；API 与 Render 均接受省略 viewport 的旧客户端。

响应模式（统一 code=0）：
- 0 points：data.frameSeq、calibrated、view、azimuth/elevation、imageBase64、spanMm/centerMm、right/up、selected；若选中有 backgroundBase64/layerBase64，只有 selected为真实附属实例才允许成对 localRight/localUp，均为单位正交向量；显示模式 approximate/originalTriangles/renderedTriangles（完整成组）。exactDisplay=true 时原始帧必须来自未降面的真实几何，approximate=false且 rendered=original≤1.5M；普通display仍≤1M，R exact frame(0 points)提供真实计数，永不从proxy计数伪造。
- 1 point：data 恰为 frameSeq 与 hit（null 或 `{instanceId,linkId}`，linkId可null）；返回命中的实际 instance，不返回整景 PNG（R内部可以有图，C不暴露无用数据）；空面点击 hit:null。
- 2 points：data.frameSeq、calibrated、distanceMm，真实已知距离；任一点未命中失败422，没有虚构数值。归一化点表示可见图像半开像素域，端点0/1映射至最近边缘有效像素（x=1最后一列、y=0最上行），不得超出 VTK 设备坐标；明确测试四边/角及图像内外，outside参数拒绝、不夹持为命中。前端标明未校准模型尺寸的物理不确定性；支持配置单位换算，不改变 server mm。
示例：
```json
{"code":0,"message":"Success","data":{"frameSeq":43,"hit":{"instanceId":"arm1","linkId":"jaw_link"}}}
```
```json
{"code":0,"message":"Success","data":{"frameSeq":44,"calibrated":true,"distanceMm":142.857}}
```
后台必须request-aware验证输出：0点必须整套与请求 viewport 一致的真实单帧RGBA PNG+有限且可重放相机和真实display/exact stats，成对有效图层/局部basis；1点仅真实命中scene id及真实rig link或明确R 422 NoSurface→hit:null，不能从非法/缺失selected推断miss；2点仅明确有限distance、无image/LOD。违反协议502，不可计作成功。right/up单位且正交，真实 PNG 检查尺寸/模式/alpha/解码；预览精确6/7字段及真实512×360 PNG；rig真实link/control不重复、有限合法范围；raw GLB验证结构、体积及相关资源再持久化，而非只验magic/header。后台 resolve 优先根据本队资产或可读库模型+revision确定数据，pins校验同组装实际依赖，完成每实例独立授权/manifest验证后，重复的已验证相同bytes+format可dedup wire alias而保留独立pose/scale/preset/metadata、仍计实例faces；不能仅按pin instance或公共assetId盲目合并不同文件；校验输入实例数量、position/rotation/scale、joint bounds和 parent link；已知 exact超限可在入 native前拒绝。用 R frame display / exact 分支、最终 fresh identity/revision+pin验证，任何变化拒绝，用户刷新。API 的 response shape 必须验证所有必要字段、PNG及向量类型，不能把缺字段/无效颜色当可用帧。Render busy HTTP503/Retry-After 传递可感知等待，前端仅对当前仍是最新的幂等frame意图执行最多一次带jitter退避（例如250–1000ms，并校验/限制Retry-After≤2s；不得循环），camera/scene/selection generation变化取消等待重试；每次私网调用至多一次经确认的precompute integrity retry，不叠加无限重试；HTTP503 transport由Axios处理，业务503独立显示，取消不触发保存。
### 4.2.3 · POST `/api/workbench/v1/editor/save` · 新建组合或覆盖原模型

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| kind | single/assembly | 是 | 单体只能覆盖已有可编辑单体；新建为 assembly |
| id | UUID | 覆盖 | 已存在 asset ID；创建 omit |
| expectedRevision | int | 覆盖 | 0..2^53−1，不加则不可覆盖 |
| requestId | UUIDv4 | 是 | 本次保存幂等键 |
| name | string | 新建 | 1..128 名称后缀，系统 prefix；覆盖名称按已有明确规则 |
| scene | Scene | 是 | 非空；单体仅同asset一项、零位移旋转、无附件/历史pin |

新组装示例：
```json
{"kind":"assembly","name":"Wafer Handling Station","requestId":"2b4fa203-7c0d-41b5-861a-14e9ba5a7780","scene":{"schemaVersion":1,"instances":[{"id":"a","assetId":"d16091e1-d7f9-4a12-b23d-10fe265fdab0","assetRevision":3,"positionMm":[900,0,200],"rotationDeg":[0,0,0],"joints":{"shoulder":0.2}}]}}
```
成功 data `{id:UUID,revision:int}`，重新校验当前workspace和actor权限后，在检查当前revision CAS之前先查同scope/actor/requestId与规范指纹的已提交结果：完全一致返回原始id/revision快照，即使当前资产随后又被覆盖；前端收到较旧revision重新加载最新。若目标随后软删除/发布锁定/权限已撤销，按当前授权与状态返回失败（不是重放历史写操作、更不得复活）。创建 replay 与覆盖 asset_write_ops replay均绑定实际scope/actor/key，先校验当前可执行状态再查一致已提交结果。已处理中不二次执行，未知结果继续同一requestId并查询/回放；新requestId且expectedRevision已过时或同ID不同fingerprint均409。浏览器timeout从不代表保存失败，不可自动换新ID；PG恢复记录负责幂等reconcile，不产生两次逻辑覆盖。测试CAS后ACK丢失、随后overwrite、跨actor/workspace同key及两Pod并发。单体保存支持尺寸校准/关节预设，不把位移/旋转写成单体原几何。库标准模型不能修改/校准；仅允许实例变换和合法关节。
- GLB ≤1M exact且有尺寸目标：R resize 真正写入校准几何、scale恢复1，重新七预览。
- 密集 GLB >1M display-only：保留完整原 bytes，保存权威 scale metadata，重新 display preview，不将 proxy 作为原模型。
- URDF/ZIP：保持原URDF bundle，按平台实际规则保存 dimensions/scale/jointPreset，并验证真实 native预览；如 exact 容量允许生成私有 derived GLB。仅保存参数不隐式重写URDF XML/网格（用户只要求逻辑覆盖，不伪造几何修改）。实际原档重写需独立几何功能。
- assembly：完整 authority scene JSON + immutable source pins（同逻辑对象覆盖，后台依赖安全保留），重新预览；exact derived merged_glb 可选。不因高面数仍可 display 的正常组合必须导出 GLB 而拒绝保存；若 display native 超预算明确失败。
CAS 完整文件候选策略如2.4，所有 7图/模型元数据校验合格后才提交，失败保持原当前记录。失败 examples 422 scene/limits、409 stale revision/in progress、403 locked/library/role、503 storage/render temporarily unavailable。保存成功后 UI 更新 asset ID/revision 并进入我的组装/模型真实列表，而非下载。

## 5. 嵌套类型与验证边界
### Render Node / Scene
| 字段 | 类型 | 约束/protocol |
|---|---|---|
| id / asset | string | ≤64，ASCII `[A-Za-z0-9_-]`，unique instance ID；asset引用本次文件 alias |
| position / rotation | number[3] | mm ±100000 / deg ±360000，finite |
| scale | number[3] | optional 默认1，each 0.000001..100000 |
| parentId/linkId | string/null | 同时出现或均空；parentId按ASCII instance ID；linkId是URDF原生名称，控制字符/非法Unicode排除、≤255、允许点/冒号/合法Unicode等原名，必须真实属于父rig；无循环，不允许 self。过长/不可表示的原生名称在导入/rig验证后明确拒绝，不让用户得到无法编辑的模型。 |
| joints | object name→SI finite | optional ≤256；原生 joint名称控制字符/孤立surrogate禁止、≤255、保留原名；值±1e6，实际native upper/lower更严格；静态非 rig 不允许joints |
| rigs | string[] | unique≤24，必须实际被nodes使用且有对应上传文件 |

### Workshop Instance / Pin / Scene
| 字段 | 类型 | 约束 |
|---|---|---|
| Scene.schemaVersion | const1 | 默认1 |
| Scene.instances | Instance[] | ≤24；frame/save非空，UI空画布不调用 |
| Instance.id | string | [A-Za-z0-9_-]{1,64} unique |
| assetId/assetRevision | UUID/int | 原模型当前revision或合法pin |
| name | string | ≤137展示名，不是权限或路径 |
| positionMm/rotationDeg | number[3] | 默认0；有限，position/rotation每分量绝对值≤100000 |
| dimensionsMm | number[3]/null | optional 用户GLB/URDF尺寸目标，单位mm，不可用于锁定标准库非法变形 |
| joints | map | SI；实际 rig控制器范围，最多256 |
| parentId/linkId | string/null | 真实父子装配关系，pair |
| pin | {assemblyId,instanceId}/null | 已存合法历史源引用，不可自创越权pin |

### Controls / Asset metadata / Render stats
- Joint control: {name,type,lower,upper,default}; SI，lower≤default≤upper；only independent nonfixed controls。
- AssetMetadata（protected）：id, name, kind, source, format（glb/zip/7z/urdf/assembly等实际支持枚举，library/import格式依第四份API）、revision, availableViews（实际6/7/[]）, calibrated/locked/editable, createdAt/updatedAt；适用字段 dimensionsMm, links, controls, jointPreset, originalTriangles/renderedTriangles/approximate。无模型路径、sha、secret/raw/proxy。
- R frame/preview stats：明示 approximate bool 和 original/rendered ints，display时必须全有；preview额外 dimensionsMm；exact无 approximate 字段或错误，禁止 silent LOD。
- R camera：right/up及localRight/localUp finite length3，真实相机单位正交basis/tolerance；C/R返回center每分量±1e7mm，span .01..1e7mm，必须可被相同协议无损重放；auto camera超限场景明确422，禁止假clamp或返回无法重放的姿态。保持view标识而非把top/bottom转换为截断orbit角度；数据 shape和 image PNG严格结构解码。典型 message 仅技术示意；不能以模拟示例假装真实几何结果。
- Header Content-Length 可信校验、multipart完整、严格允许 MIME，raw GLB version和length一致、JSON仅 envelope字段。无法解析/不匹配 response → Workshop 502不返回 partial data。

## 6. 双方生产实现机制（设计要求）

### 6.1 运行架构
```mermaid
flowchart LR
 U[Browser Canvas2D] --> P[Workshop API]
 P --> DB[(PG assets / assembly / config)]
 P --> M[(MinIO source + previews)]
 P -->|private synchronous HTTP| R[K8s Render Service]
 R --> P1[Render Pod 1: pinned native thread]
 R --> PN[Render Pod N: pinned native thread]
 P1 --> V[VTK/OpenGL offscreen · Mesa llvmpipe]
 PN --> V
 V --> O[PNG / exact cell picks / internal GLB]
 O --> P
```
Render Pods 按实际 CPU/GPU能力独立配置，无数据库连接，无固定副本数；同 Pod 内不允许多个 event loop/native thread 操作同 OpenGL context；`WORKER_MAX_INFLIGHT` 的 admitted semaphore 限制解析+执行，pin未来结束释放；预览共用 slot 1，服务 busy并有 Retry-After，API pool 及 body spool bounded；健康探针不能依赖长业务 GL 渲染完成。native stall 超过配置的实测可接受时限时标记unready停止新admission、drain；有界优雅期后由部署进程监督器重启卡死进程，不尝试通过HTTP/Future取消强杀native线程或虚假释放；正常在途较慢不立即重启。启动时初始化 native context（OSMesa/Mesa llvmpipe CPU或配置特定GPU），验证设备类型，错误 fail readiness，不随意回退混报。
### 6.2 缓存、降面与资源防线
- 内存缓存依实际源码 digest+scope+budget/renderer version/pose相关必要参数；单工作区隔离，任何全局共享 derivative 必须明确资源安全及数据授权边界。Cache 存 display衍生，不作为持久权威，不跨队泄露。Bounded LRU/bytes；现有内存cache上限24MiB/6 proxy entries、32 stats entries；可选共享私有proxy cache默认关闭，scope/source/version/cap派生HMAC object key及内容MAC，最大24MiB，单daemon I/O、750ms deadline、10s cooldown；坏MAC/错scope/cap/version或超时视为miss并受控本机计算，不直接读取为权威。专用bucket生命周期TTL清理孤儿衍生对象（以实际运维设置，不能承诺即刻删除），不储存主资产。禁止将workspace资产URL/secret对外。
- 先预检实际顶点/三角面/纹理解码像素/ZIP解包和 URDF 模型层级，再分配 display预算；一实例多次共享 source 仅节约解析，不免 scene triangle计数。现有GLB accessor合计≤7M/源、深度≤64、nodes≤1000、meshes≤512、单图≤4096边长；URDF visuals≤512、vertices≤1.5M/源并上限face。必须同时保守预检整个可见scene的顶点/accessor/visual instances及不同pose/scale解码副本，达到预算时明确422；不能仅凭少量faces接受巨量无引用顶点。测试24不同native poses、重复密集源、压缩多包及少face大量vertex，依据真实CPU/内存决定 aggregate 阈值。高复杂场景拒绝而不是 OOM，exact不依赖 proxy。
- 已实现 proxy/static reduction 使用 VTK topology保留、限制纹理和 drift；独立 URDF link降面研究无验证前默认 off。不要把所有 URDF强制导入即降面、损失关节/颜色；计划如需调整上限仅在真实混合厂商资产与1CPU/2GiB测试支持后配置。
- 当前 VTK `SetMultiSamples(0)`，native直接 framebuffer RGBA PNG，无已证实抗锯齿；用户对边缘有期待。生产质量改进候选：仅在隔离 Benchmark 比较 2× supersample +正确 premultiplied alpha/Lanczos downsample、或受支持 FXAA；2×超采样像素成本约4×；比较相同相机、透明图层/线缘、P95 CPU/内存峰值，保持原始输出像素/深度与measure映射；六轴旧route字节相同是硬gate，若无法保证不在旧route启用。未有质量/资源通过证据前不承诺启用或修改所有请求。
### 6.3 错误、幂等、响应边界
| 情景 | 处理 |
|---|---|
| R token错误/公网 | HTTP401/404拒绝；C 访问 scope失败403 |
| Content-Length不合法/超body | HTTP413；body慢30s HTTP408；断开400；不进入 native后处理 |
| 校验明确不匹配 | 503 asset-integrity + Retry-After:1，只一次真实 precompute retry |
| JSON/选项/格式/几何非法 | 合法语法字段/格式/几何不合法业务422；损坏 JSON syntax、Unicode scalar、multipart syntax为HTTP400；旧客户端已兼容HTTP错误，保留正常请求 |
| 预算内 exact无表面 | 单点 hit:null via C；两点失败422重选 |
| 过载/timeout/异常 | 503/502错误，不造假图、不放回尚在运行 native permit；最新幂等帧有界退避，保存用相同requestId回查 |
| 输出不合格 | C 502：MIME、长度、shape、PNG解码/GLB header validation，拒绝部分图/元数据 |
| stale frame / asset revision变化 | C revision409；FE stale frameSeq丢掉不闪回 |
| MinIO/PG失败 | 不发布或覆盖原 manifest，候选可恢复、只清理无引用且确定未提交对象 |

### 6.4 安全、观测与验收
開放私網路由、X-API-Key、TLS、NetworkPolicy身份及 Worker真实CPU资源测试；实际业务可观测：action/outcome低基数、明确区分 transport HTTP 与业务 code（HTTP200/code422/503不算成功）、body parser/compute/response bytes、latency P50/P95/P99、busy率与队列/真实 inflight、native context异常、缓存命中/eviction/bytes、faces original/display与texture预算、cgroup CPU/memory/temporary spool峰值。记录opaque server trace关联、真实backend mismatch、integrity retry success/failure、frame stale/drop与队列延迟、pending save/lease age、candidate GC defer/error、source auth/revision conflict。告警依据实测baseline配置：持续busy/503、memory.peak接近limit/OOM/cgroup throttling、native stall、PG candidate/reconcile过龄、缓存超限/egress峰值；PG共享计数按source/global聚合，Render metrics按instance汇总；禁止以用户ID/mesh hash作为指标标签，日志不得输出模型内容或秘密。通过真实 Windows及Linux llvmpipe运行、故障注入、合成与厂商资产、权限及竞态测试。GPU 如需启用须实际实测，不从 CPU证据推断 GPU稳定/速度。
### 6.4A 输入与模型安全边界（严格执行）
- Multipart options 必须从实际有界字段 bytes 严格 UTF-8 解码；不使用 Starlette 的 latin-1 fallback 来接受非法UTF8，charset仅UTF-8。拒绝重复 Content-Type/Content-Encoding/Content-Length、重复或歧义 part headers/name、非法 boundary 或 body终止/trailing content；合法escaped pair/原生Unicode接受，孤立surrogate/非法UTF8→HTTP400，合法结构字段不满足限额→业务422。身份/总大小准入在解析前。
- ZIP/7z: 不向宿主路径解包。归档 canonical relative path 唯一（目录也参与重复检测），拒绝NUL/control、绝对/drive/URL/backslash/穿越root、symlink/hardlink/特殊文件；未引用的安全嵌套归档原样保留但绝不递归解包或执行；仍允许有效 archive内相对依赖含`../`但归一化后不能超根，包依赖必须唯一可解析。合法未引用 license/readme无需当作mesh加载。压缩展开以实际 bounded streaming read/CRC而非只信declared size；超实际总/单文件预算立即停止。7z 使用有界子进程及RLIMIT/Windows Job Object、现有6秒parent timeout、限制内存/CPU/临时空间；parent stdout增量读取、最多64MiB+1MiB协议开销，超量 kill+reap，不能 subprocess.run 无限缓冲后校验。最小继承env、无主资产凭据及网络、服务容器低权限只读，不能仅因子进程隔离自称完整沙箱。
- GLB 先验证 header/chunks、accessor/bufferView 范围/stride/count/indices、禁止外部资源及未经支持扩展；URDF和DAE XML明确禁止DTD/entity/external、验证embedded视觉资源；OBJ/PLY不向外网拉取mtllib/material/texture/URI，禁止XML嵌套外部visual引用；resolver所有依赖只从已审核归档/内部bytes，Render默认deny egress（仅可选专属derivative cache允许）。
- Native parser cache实际存在进程内按内容digest的7z归档缓存（单条约65MiB）与mesh cache（64MiB/128 entries），计入容器内存预算；这些只在已授权调用完整上传、校验同一原始bytes后可复用，不能提供通过digest查询或持久跨队共享的接口，不储存workspace metadata/授权结果，不保证隐藏缓存时序。若企业需要strict tenant隔离，禁用或按可信scope分隔并重新测量。Proxy共享cache仍严格scope/HMAC/内容MAC，默认关闭。专属cache bucket使用TLS与最小IAM（精确prefix Get/Put，无主资产权限，不需广泛List/Delete）、密钥可轮换，跨scope/version/MAC损坏未命中安全回退。
- URDF/模型导入错误只返回受控有界英文分类及必要经过净化的用户归档相对文件名/关节名，不泄露任意宿主路径、URI控件、凭证、栈、原始异常或跨队标识；日志只有低基数字段和trace id，不记录native异常含用户数据。正式gateway需实测私网R/H直连拒绝、C/R身份隔离、轮换和恶意模型边界，不能假称本机模拟已正式验收。

### 6.5 三仓修改范围（待十轮评审后）
Render：严格 per-action schema、格式/资源验证和输出契约、候选成本/质量/降面阈值测试、pin native resource、真实七图保留。API：统一私网响应 schema/PNG与 exact数据验证、最新授权/CAS、错误/完整性重试、API docs与客户端一致。Frontend：Canvas/帧控制、选中/量测/尺寸/保存真实场景、Axios，18locale；必要时修复 stale frame或不正确像素转换；不重写整套 UI。所有改动需在两种协议/历史资料、当前双视口/演示、七图保持兼容。
## 7. 迁移与联合验收
### 7.1 版本切换
Render deploy 新旧 private action 保持 preview-six 兼容，先升级所有 Render Pod具备 preview-views 再 API+FE WORKSHOP_SEVEN_VIEWS=1；混合 service保留 flag0，不能伪造 iso。生产 LOCAL_DEMO off；完整性要求全调用方发送 headers后才强制1。所有用户历史6图/旧metadata仍可用，不回填假图；新资产实际7。旧无用户模型下载路径保持关闭。安全 path/response shape变化需要真实旧客户端兼容测试，不引入不可证实新协议字段。
### 7.1A 混合版本部署及回滚
- 发布需要 Render、Workshop API、FE 同一兼容契约版本组合，不以“先 Render 后 FE”掩盖 exact span/center、stats/strict JSON 及 exactDisplay 不兼容。现有preview-six/正常旧display与6/7资产读取兼容；涉及严格exact旧client auto span=0、旧renderer不提供exact stat、旧C不识别exactDisplay，则配置发布能力或明确短暂maintenance/drain后原子切换全套，而非开放混合写入。新旧前端CDN缓存/旧tab必须 reload stale version，保存不支持请提示升级，不隐式丢请求指纹。
- `WORKSHOP_SEVEN_VIEWS=0` 保持到每个 Render replica 真實私網 X-API-Key 訪問 preview-views、实际512×360七PNG及旧六回归均通过，才启用flag1；回滚先停止新功能/flag0并drain写入，保持已存七图仍实际可读；对存在真实七图的资产暂拒绝新保存直到支持七图的renderer恢复，绝不能用旧六图覆盖并保留过时ISO。FE→API→Render回滚仅在兼容证据满足时执行，禁止破坏性降级PG 0005/0006（存在ISO或写操作/回调证据的守卫必须保留）。不能删除新格式来伪装兼容。
- 单容器1 uvicorn worker+thread env，CPU明确配置 RENDER_DEVICE=cpu/LP_NUM_THREADS=1/VTK_SMP_MAX_THREADS=1；实际容器cpu/memory requests/limits与tmp emptyDir size/ephemeral storage、原生/代理缓存及I/O limiter一致。GPU部署必须检查实际VTK renderer/device，配置标签不等于GPU已用；请求GPU但实际fallback须fail readiness，故意CPU走独立配置。
- startupProbe允许实测warmup+cold启动余量；GET /health/ready 僅私網 readiness：busy非unready，开始SIGTERM/drain或超过monotonic stall deadline（按每个native operation计时）则拒新admission、readiness503，已有许可继续持有。liveness使用进程supervisor检查或长于配置stall+drain grace的阈值，禁止把正常7–9s冷启动/七图判死；bounded grace后监督进程重启，禁止无限join/阻塞finalize；native thread本身不强杀。测试真实子进程故障、SIGTERM退出、新实例warmup恢复。
- WORKSHOP_INTERNAL_API_KEY 使用協調維護窗口輪換，避免混用舊/新密鑰造成反覆認證失敗；不支援雙密鑰重疊。真实正式 private TLS/CA、IAM、gateway deny public R/H、CPU/GPU资源及长soak作为外部上线gate。

### 7.2 验收矩阵
| 类 | 场景 |
|---|---|
| 传输/安全 | auth/path/body size/hash/short read、wrong MIME、duplicate keys、oversize/unexpected response、private route网关拒绝；旧失败 envelope |
| 解析 | GLB内嵌纹理、URI、degenerate/空mesh，实际厂商 URDF含STL/DAE/GLB依赖、路径/压缩包、raw URDF、native mimic/连续与多轴 |
| 几何 | exact距离已知、零距离、反序/失配点，坐标方向、mm/rad、top/bottom/真实iso、旋转/位移/挂接父link、动态关节、尺寸原始与显示 |
| LOD | 低面 exact、1M/1.5M/3M限制、重复模型、多模型竞争 budget、质量不合格拒绝、cache cold/warm、P95/峰值CPU内存；不伪造精密结果 |
| 画质 | RGBA alpha、透明背景选中图层、正交六/七真实内容、边缘抗锯齿对照和资源，旧六兼容；失败图像不显示 |
| 交互 | 最新frameSeq、连续拖动/取消/重试、测量线/距离保持、UI显示 approximate、空画布/模型库、保存及历史 |
| 持久化 | 组装 pins、同asset CAS、多文件覆盖、软删/并发读、旧引用、候选失败/崩溃、跨队拒绝 |
| 运维 | 跨Pod actual load/backpressure、取消 native仍持 permit、优雅终止、readiness、内存/CPU资源、网络异常重试一次；正式 GPU与真实公司部署需独立验收 |

十轮架构师与资深后端评审记录另存，逐版核对实现与契约、做真实修订后再改 runtime。没有实测依据不扩大 limits，不用"没有任何 bug"代替验收证据。

**Round7 额外验收：** final CAS 前人为设置source overwrite/unlist/ACL撤销 barrier、target并发published、source pin复制后原source软删、合法持久assembly关闭重开、同源多个不同pin/pose，均需实际并发测试；原生URDF不等比C输入拒绝回归。

### 7.3 Release gate trace（逐项有数据才可判定）
| Gate | 实测范围 | 验收证据 |
|---|---|---|
| G1 机器契约 | 9 R POST+3 C POST、私有H probe、mode-specific请求/响应、malformed语法/UTF8/multipart/重复header、no public raw GLB | docs verifier + HTTP原始错误形状/大小/动作负例；旧六图同build/renderer/fixture真实比较，不以跨Windows/Linux字节差异误判 |
| G2 Native Render | Linux实际VTK：合成独立已知坐标/精确距离/容差、SI mimic/prismatic、旋转parent+mount、角/边像素、真实iso、归档安全 | 实际 raw 7z合法rig/preview并保存重开；encrypted/overlimit/CRC/bomb/XXE/外部URI负例；R底层native非等比算法数值验证，但C仍拒绝articulated非等比尺寸请求（保持当前范围），C合法等比save→reopen→save不累乘 |
| G3 API整合 | 真PG+MinIO+真Render HTTP；所有权限和revision；CAS前确定性barrier、来源/target race、独立pins/GC | CAS提交后ACK丢失与提交前故障分别确认实际当前manifest、候选和refs；失败/回滚后读原完整bytes而非只检查status；旧6与7保留，flag0下既有七图写入暂拒绝；Image/Text legacy/callback均回归 |
| G4 浏览器 | 真浏览器 protected UI、旧tab/epoch、stale frame/drop、量测同画面、蓝线、选中、6/7、单体/组装保存重开 | 网络记录无GLB/URDF下载；普通display两源各≤1M、总1.2–1.5M→proxy≤1M再exactDisplay真实original=rendered<=1.5M（无新增路线）；单源1.2M或总>1.5M exact明确422，但列表选择/普通变换/小场景仍可操作 |
| G5 性能/故障 | 同Linux/cgroup/CPU Mesa版本、原fixture与duration复现实验1CPU/1GiB和2GiB、inflight1、4 replicas 1及2 RPS，mixed GLB/URDF+7图+exactDisplay冷/暖 | baseline旧测1 RPS 60s 60/60且P95≈1509ms，2RPS有受控503非SLA；重新记录成功率/正确性/503、p50/p95/p99、CPU core·s/cgroup memory.peak/RSS/spool/throttling；慢读/慢body、cancel、hung native进程监督及恢复，实际无OOM/无意外重启/无无限排队；长30min/4h soak另列目标测试，短测不能替代 |
| G6 生产外部 | 公司真实TLS/IAM/NetworkPolicy/SSO、实际同事AI与厂内异构模型、真实目标资源与长期压力 | 本机无权代验收，仍外部门槛；默认旧协议并保留关闭新能力的部署控制，不能报告已PROD |

基线测试入口包括 API `test_v23_boundary_storage.py`、`test_v23_native_archives_e2e.py`、`test_v23_composed_e2e.py`、`test_v23_dense_e2e.py`、`test_v23_display_contract.py`、`test_v23_platform.py`、`test_v23_schema_pg.py` 及 Stage1/2 的真实 callback/worker fixture 和 Text fixture；复用已有基线与针对新契约的新增用例。Gate记录三个候选SHA、OS/GPU或Mesa真实backend/driver、cgroup/CPU/内存配置、运行命令、实际通过/失败/skip理由与原始证据；缺Docker/缺opt-in为UNTESTED而非PASS。严格几何结果用独立已知坐标计算并预声明容差，不拿同一实现结果作oracle。未完成正式环境证据不得提高上限或声称容量/SLA达标。

### 7.4 V2.4 当前实际本机验收（实施后更新）

| Gate | 真实证据 |
|---|---|
| G1 | Windows jsonschema 12 POST + 1 private health GET，31 schemas，31 examples，6 nested multipart，23 negatives +5 additional positives |
| G2 | Render 0de9be9a8244cedc310a18b0d3792e920a786b5c，174 Windows tests/Ruff，真实OSMesa/llvmpipe CPU readiness；native FK/归档/图像/完整性边界 |
| G3 | API b531605ee49d04b7dc4e42940617e895e04af851 + Render上述，PG16/MinIO/CPU Linux VTK 实际 integrated tests 6通过：精确帧/选中/测量/坏响应/source+target CAS/pin/replay/rollback，以及native archive/composed/platform/真实双来源HTTP callback；strict transport 16通过（actual slow-drip hard deadline） |
| G4 | FE 9e1786b94cb347f92aa719de84accf6cec4891d8，48单位、TS和build；实际Chromium exactDisplay切换、容量422保留列表、503一次重试、同画面距离、旧响应拒绝、save/reopen、18语系、15组实际截图捕获；真正等角gallery，原始编辑器orbit不改 |
| G5 | 精确Render SHA同上，Linux cached依赖overlay image sha256:d9e941cbac90891936358ca0eb85bb3d1792e384c752545f7faf715f8f24d2dc，4 replicas ×1CPU/1GiB/inflight1，strict multipart integrity，llvmpipe实际Backend；见下表及故障探针 |
| G6 | 正式环境未完成；实际公司SSO/同事生成服务、GPU实测、K8s真实运维、正式IAM/TLS以及长时资源soak仍为外部门槛，默认关闭尚未验证的新模式 |

| 四副本同dense场景 | 实际成功率 | 成功RPS | p50/p95 | aggregate CPU |
|---|---|---|---|---|
| 1 RPS ×60s | 60/60真实PNG，0拒绝 | 0.998 | 1067/1444ms | 63.09 core-s |
| 2 RPS ×90s | 177/180真实PNG，3受控HTTP503 | 1.954 | 1223/1856ms | 209.262 core-s |

场景原始1,996,570 faces → 983,040显示，34.31MiB双源，4/4冷warmup 6.66–7.32s；各pod无OOM，真实容器停止并清理。cgroup peak最高1024.0MiB、process RSS峰837.36MiB，**1GiB触限无余量，不可作为生产安全配置**。2RPS有3个503（记录不含message/headers，不将其全部断言为busy subtype）。与旧同场景基线（1 RPS p95 1509ms、2 RPS 152/180）比较本次更少503，但只是一场有限短测，非长期SLA。建议申请1CPU保证与2GiB内存并于目标环境测量峰值/并发；2GiB主要增加headroom，未在同G5场景实测前不能宣称速度提升。

实际native fault probe：dense工作注入50ms compute timeout / 200ms stall budget，约346ms返回HTTP503“Render compute timed out”，无asset-integrity标志；native仍执行时readiness503、新admission503，随后真实llvmpipe恢复，OOMKilled=false。没有在此次故障探针实测客户断线（已有unit cancellation tests），K8s supervisor真实重启仍需G6。以上是本机G1–G5有限证据，不虚构正式上游和生产结果。

**V2.4 安全加固補充：** 公開 Workshop API 可選擇 `X-Expected-Workspace-Id`（canonical、非 nil、全小寫 UUID），僅在不提供 `X-Workspace-Id` 的隱式隊伍範圍使用；兩者並存／重複／非法為403，有效 UUID 與官方當前預設隊伍不一致（含無可用隊伍）為409，要求重新取得 access/context。此標頭只檢查，不授權、不切換隊伍。JSON body 以20秒總接收期限、公共16／私有 callback 4 個接收槽控制慢速／不完整請求，超時 HTTP408，容量滿 HTTP429；接收槽於實際 handler 執行前釋放，與生成任務或長 I/O 無關。新 Text/Image 交付的靜態 PNG 不限制固定寬高或 RGB/RGBA 色彩模式；每張 ≤8 MiB、每軸 ≤8192、總像素 ≤16,777,216（沿用 Gallery 既有解碼預算），任務驗收與已儲存 AI 資產檢視共用實際解碼規則：拒絕 APNG、CRC 不符及 IEND 後殘留內容；原本私有 Render request-aware frame 規範不放寬。

### 前景儲存、匯入與容量保護（公司聯調修正）

- API 每個實例最多 2 個主動 editor I/O 與 2 個前景等待者；儲存、匯入、上傳最多等待 2 秒。互動 frame 保持快速拒絕；超額回傳 HTTP 503 / Retry-After: 1，不建立無界佇列。
- 私有 Render 正規 HTTPS/固定 origin 回傳 HTTP 503、單一 Retry-After: 1、JSON 精確 envelope `{"code":503,"message":"Render worker busy","data":null}`（沒有其他拒絕 reason）表示尚未開始 native compute。僅前景作業的純計算呼叫最多重送 3 次，退避 1/1.5/2 秒加 0–0.25 秒 jitter，共用原有 save deadline，不與 integrity retry 疊加。
- 任意 503、timeout、socket reset、compute timeout、格式不符、其他 private reason 不可重送；不自動重送公開 editor/save mutation。容量仍耗盡時保留既有 revision 與相同 requestId，使用者可手動再試，禁止偽造成功。
- GLB 校準時若已驗證的原始模型只能因明確 exact export 面數、vertex/texture 或 32MiB 衍生檔案上限拒絕，保留原始 GLB 並儲存 authoritative scale、重新產生預覽，後續組裝沿用原始依賴與 scale。一般 unsupported/格式錯誤仍拒絕。實際模型幾何裁切不適用此 fallback。

私有 Render 核心 9 POST + 裁切 feature 4 POST（surface-cut-capability/source/preview/derive，見 surface-cut-feature-contract.md）以及運維 GET /health/live、/health/ready；舊 /health 為私網 readiness 相容 alias。Workbench editor 路徑以本 AP prefix 送往 Workbench backend。

私網 GET /health/live 200 data.alive=true，僅 process health；GET /health/ready 200 data.ready=true、backend 或 HTTP503（未初始化、drain、native stall）。正常忙碌不等於 not-ready。舊 /health 保留 readiness 相容，最新 K8s 與 Workbench client 使用新路徑，不對公開 OAuth2 host 暴露。


### 2026-12-28 GLB 預覽相容性
2026-12-28 靜態 GLB 預覽相容性：inspect/frame/preview-six/preview-views 及 URDF visual 的合法 core fallback 不再因 optional extension 被一律拒絕。支援 Draco、Meshopt、mesh quantization、texture transform、WebP、GPU instancing、靜態 triangle strip/fan、sparse accessor 的有界 canonical decode；光學 PBR extensions 採 base-color 近似。原檔保持不變。無 core fallback 且未知必需 decoder（例如 BasisU/KTX2）、外部資源、非靜態模型、損壞/超預算仍回報明確 422；decoder 暫時不可用回 503。保留 32 MiB 與既有幾何/texture budget，精確修改與匯出仍遵循原格式契約。

12/30：URDF mesh scale 允许合法非零、有限负分量，镜像时修正 handedness/winding；真实 link/joint 原生名称上限沿用 catalog 255 字元，不改变 ASCII instance ID/alias 64；Compose bufferViews/accessors 复用 compat 8192，保留模型 bytes、实际解码与场景预算。

### 2026-12-31：URDF GLB visual 連桿座標及畫布互動修正

- 原有 ROS→Render 世界基準不變。內嵌 GLB visual 可源自符合 glTF Y-up 的轉換或舊 raw ROS-Z-up 資產。只有完整可比的真實 collision STL 證據、多個連桿一致支持 inverse Y-up→Z-up、沒有矛盾時自動修正；否則保留原先 convention 並記錄診斷，不阻斷上傳、不變更模型原始 bytes、不新增 API/DB 欄位。Standalone GLB 不適用此 URDF 局部修正。七視角、編輯 frame/rig 與組裝 export 共用 articulation。已持久化的舊 PNG 不會因部署自動變更，需確認原件後重新渲染。
- 單模型／未選組件拖曳為相機操作：水平拖右減 azimuth、向下增加 elevation；相機 center 與畫面希望平移的世界位移方向相反。組裝已選 instance 為物件操作，使用既有 view right/up 將滑鼠方向轉成模型 pose，保留 joint 與 attachment 局部坐標語義。
- 指標移動時僅在 Canvas 2D 對現有 raster / selected-layer 做 requestAnimationFrame 合成，平移為像素正交映射、旋轉為暫態 affine 近似，沒有傳原始模型到瀏覽器或逐指標派送 native render；放開指標後正式 pose/camera 送 Render，保持中間態直至對應最新權威 PNG 解碼完成才原子覆蓋。取消、視窗尺寸/模式/視角切換及陳舊回應不保留錯誤中間影像。

### 私網持久靜態 GLB 互動代理

`POST /api/render/v1/lod-build` 僅可信 Workbench 私網 X-API-Key，multipart `asset` 為原始 GLB，`options={"sourceSha256":"..."}`；每檔既有真實 SHA/size header 。Render 軟目標 100k、必要品質回退 250k，無法安全降面保留原件，不新增使用者拒絕門檻。回資料 `{sourceSha256,algorithmVersion,sourceFaces,sourceBoundsM,sourceAnchorM,sourceDimensionsMm,sourceCornersM,status,lod}`；`status=ready` 才有 `lod:{faces,sha256,bytes,base64}`，not_needed 或 unavailable 時 lod=null。版本 workbench-static-lod-v1，原始 GLB JSON marker 禁當作原檔。

既有 frame/preview-views/preview-six 在 interactionProxy=true 且無 pick points 情況可額外帶 `displayLods:{alias:{sourceSha256,algorithmVersion,sourceFaces,sourceBoundsM,sourceAnchorM,sourceDimensionsMm,sourceCornersM,proxyFaces,proxySha256}}`；每個 alias 必須存在 static uploaded GLB，marker/SHA/真實代理資源預檢一致；原始面數仍按 L0 計算，不誤認代理是精確模型。精確操作禁止上述參數及代理標記（即使未帶 descriptor）。業務 422 `Display LOD rebuild required` 或 `Invalid display LOD metadata` 時 Workbench 一次回驗證過 L0；其他錯誤不重試。持久化資產、權限和精確鍵清理在 Workbench，Render 不連 PG。舊部署先更新所有 Render pods；API 舊資產無 LOD 仍可使用既有动态显示流程。

**全屏細節預覽（2027-01-01）**：沿用 frame 接口，僅顯式 `detailPreview:true` 可用 64..1600/軸且總像素 ≤1,800,000（前端請求 1600×1120）。僅 display-only、無 selected/points/exactDisplay；私有 Render 必須 interactionProxy=true。回單張 RGBA PNG，正常編輯維持 ≤700,000，選取/量測及原檔契約不變。高畫質失敗保留 1000×700 預覽，不重試。

### 裝配操作（相容性追加）
* R rig 維持原 links/controls 介面，C 模型詳情/editor/open 回傳 `mountPoints`，每項 `{linkId,kind}`。kind 為 `flange`、`left_flange`、`right_flange`。這只是依明確原生 link 名稱判斷的推薦位置；未知或歧義時為空，所有既有 `links` 仍可手動選取。不可用最後關節或 TCP 推測法蘭，不改變舊裝配的 linkId。
* R frame / C editor/frame 的選中且非 pick/measurement 帧回傳可選 `selectedWorldPose:{positionMm,rotationDeg}`。positionMm 為世界毫米，rotationDeg 為原生 Euler XYZ 度數。由當次已解析的世界矩陣求得，與渲染、縮放及 FK 一致。僅使用當前場景與選中物件對應的最新 frameSeq；解除安裝將該世界位姿與清除 parentId/linkId 在一次編輯中套用，子節點維持其原生相對座標。超出既有 scene transform 範圍時不得 clamp。
* 安裝操作使用既有 Scene parentId/linkId；預覽預設連桿相對零位姿，使用者可調整。確認前不保存，取消不改變原場景。不新增 DB 表/路由，不傳遞模型二進制資料。
