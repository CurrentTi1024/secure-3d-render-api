# Image2CAD 开发接口规范 · V2.4
2026-12-29 ｜ HTTP API v1 ｜ 平台设计确认／联合开发契约（未切换正式服务）

**2026-12-30 平台兜底終止：** 12/30 現行 Workbench 自身終止契約（Image/Video 與 Text 共用）：正式 claim 時以 PG 時鐘固定 generationDeadlineAt，Image/Video 預設 600 秒、Text 1800 秒（PG job_runtime_config 各來源列的 generation_timeout_seconds，新 claim 取快照）；排隊、BUSY、execute HTTP 不計。delivering 不延長期限，最多為 min(原期限, delivering 時間+delivery_timeout_seconds（預設120）)。首次到 deadline 查精確 receipt，缺失／不合法到固定 deadline+reconcile_grace_seconds（預設60） 再查一次（單次讀取整體10秒；Worker 掃描、PG/儲存中斷或重啟可能造成延後）。有效終態依原流程；最終仍無有效 receipt，PG 鎖下原子 failed、釋放 Workbench 邏輯名額、清 lease/due_at、discard staging 資產、記錄 callback_receipt.platformTimeout；GENERATION_TIMEOUT（未 release）或 DELIVERY_TIMEOUT（已 release）。成功回呼後交付驗證另有快照中的 delivery_timeout_seconds（預設 120 秒）。禁止逾時終態後任何 stale callback/claim 更改結果；手動 retry 建立新 attempt 和獨立資產路徑。服務仍應在自己的硬截止停止推理及寫檔，Workbench 兜底僅撤銷平台授權，不能證明遠端物理 GPU/API call 已停止；Image 本地每 Pod 原子鎖，Text 實際 API key 容量節制依 provider。晚到匹配的終態 callback 對舊模型及七視角嘗試即時精確刪除（5 秒預算，失敗以原 file_ops 兜底），無 callback 則每日 GC 依 existing orphan grace 清理並於 receipt retention 窗口重新檢查同一組 keys；逾窗口若晚到 callback 仍可重登。receipt 依既有 retention 保存。無新增表欄位、無外部 wire 變更。

**Provider 強制邊界（需雙方實機驗收）：** 取得 claim grant 前先原子預留真實容量，容量不足回明確未受理 BUSY；只有 grant ACK 才啟動一次。自 grant 後使用單調時鐘執行 Provider 本地配置期限（預設 Image/Video 600s；Text 1800s）；目前 claim ACK 未帶截止時間，Workbench DB 值與 Provider 硬期限需雙方協調，不會自動同步。到截止立即取消可取消的計算、禁止新的推理／LLM 呼叫及後續模型或預覽寫入；無法硬中止的 GPU kernel／外部 API 呼叫仍佔用實體容量直至實際停止，繼續拒絕超量請求，不冒發 delivering／權威 failed。確認計算與寫入不再進行後，依既有 callback/receipt 發 failed（GENERATION_TIMEOUT）；若平台已終止，此回呼只按遲到回呼規則處理，不得翻轉狀態。不得自行重跑已授權的 executionId。Workbench 的邏輯 permit 與 Provider 真實容量是不同層；60 秒後僅由平台有限對帳兜底，不保證遠端硬終止，不新增 wire 欄位。

**2026-12-29 派送終止規則：** 正式生成派送（Image/Video 與 Text 分開配置）：`workbench.job_runtime_config` 按 scope：image_video 的 `max_dispatch_retries=3`、`dispatch_retry_base_seconds=30`、`dispatch_retry_max_seconds=90`；text 為 1/60/60。 僅未取得 PG claim 的 BUSY 或逾期未授權派送可重派；Image/Video 初次加三次最多四次 execute；Text 初次加一次最多兩次 execute，退避預設 30/60/90 秒（image_video `dispatch_retry_base_seconds=30`、`dispatch_retry_max_seconds=90`，線性、無抖動，尊重較長的 retryAfterSeconds；0023 遷移整合至 runtime scope），Worker 空閒掃描每 60 秒。逾限以 DISPATCH_RETRY_EXHAUSTED 終止、原子釋放暫佔名額、失敗 staging 資產不發布；明確不可重試的 HTTP／業務 400/401/403/404/405/413/415/422 未授權時直接 DISPATCH_REJECTED。未授權舊 claim 拒絕；已授權的任何異常不得再次 execute 或提前釋放；僅在固定截止與寬限內核對精確 receipt 或接收權威回呼，最終仍缺有效終態時平台原子撤銷邏輯授權並標失敗。手動 retry 同 Job 新 attempt，自動計數歸零。正常排隊不增加次數；沒有新增表、欄位或外部 wire 變更。

**结论：沿用 V2.3 完整规范，生成链路改为非同步 Callback。** 现为 13 个 POST：Image2CAD 6 个（5 个公开互動、1 个私網 execute），Workshop 7 个（含内部 callback）。Image2CAD 不连接 PG，不要求 Pod 间共享内存，不假设固定副本数。Workshop PG 是生成任务状态、分发授权和逻辑并发的唯一权威。模型服务负责单 Pod 实际推理限额、真实输出及完成事件。本稿是现行 V2.4 契约；三仓已有 V2.4 实现与本机、远端 CI 验收，正式上游／部署联调仍未完成。旧设计由 Git 历史提供，不在当前工作树维护。

**2026-12-31 Workbench 輸入相容：** Image/Video 的原始 L8 二值遮罩仍建議 Provider 輸出 PNG 0/255。若上游產生無歧義且非空的 L8 0/1 遮罩，Workbench 在儲存 selection 前無損轉為 0/255；單圖、多圖及影片影格一致。保持原始 request fingerprint 以供幂等，selectionSha256 對最終實際 UTF-8 JSON 重算，Provider execute payload 仍是原協議。非二值灰階、空 mask、錯尺寸仍拒絕，不猜閾值。

## 0. V2.3 → V2.4 变更总览

**设计原则：最小必要设计，生产级可靠性。** 优先复用现有架构与表结构；只引入对业务、并发一致性、安全或故障恢复有明确必要性的字段、接口及组件。每项新增复杂性必须有可验证的功能、边界和测试，不用省略异常处理来换取表面精简。

| 项目 | V2.3 已验证本机实现 | V2.4 变更 |
|---|---|---|
| 执行 | POST execute；PG Worker 主动查 provider receipt | execute 快速受理；先取得平台原子启动授权，模型后台推理 |
| 状态 | POST reconstruction/receipt | 删除此接口；模型 POST job/callback（claim、可选 running、delivering、succeeded/failed） |
| 跨 Pod | 模型侧需共享持久执行记录 | 不要求模型 PG；每个 Pod 本地限额，PG 原子 claim 确定唯一执行者 |
| 计量 | 执行记录 admission、released、全域／类别／Worker 约束 | 保留逻辑配额；扩充同一执行日志的当前分发字段，PG 配置行保存限流窗口，明确区分预占、已授权、不确定、释放 |
| BUSY | 上游不可用语义尚未区分 | 互動提取 Mask：明確未受理時前端退避最多三次，不入 Job；正式生成：原 Worker 同 requestId、新 dispatchId、退避，不无限循环 |
| 恢复 | receipt 轮询、可选精确重放 | PG claim 与 fence 消除未授权迟到任务；已授权等待回调；异常才读指定 MinIO 终态标记 |
| 存储 | 指定 GLB+6 PNG | GLB+7 PNG（六正交＋iso），追加一个私有 receipt.json（不展示给用户） |
| 部署 | Workshop 三独立容器，历史默认 4 replicas | 三容器不新增；各 Deployment replicas、类别及全域并发由配置决定，4 只是举例 |
| 其余 | 分割、视频来源、权限、模型审核、Render | 延续原接口与安全边界；任务中心预览枚举新增 iso，历史六视角资产兼容；Render 仅按需提供保护预览，不参与 AI 回调 |

**升级性质：** B、D 内部交互是 breaking change；不得让 V2.3 Worker 轮询已移除的 receipt。圖片 A 不變；視頻 A 於 2026-12-29 精簡為四個無狀態路徑：upload / segment / propagate / preview，C 正式視頻 selection 改 propagationId；C 調用路徑不變，job/preview 的 view 新增 iso，任务详情提供实际视角可见性，前端七视角 UI 适配。第 7 节列出双方落地和统一切换要求。所有示例采用合成 ID 和占位地址。

## 1. 模块职责与公共规范

### 1.1 模块定位

Image2CAD 将用户选定的图片或视频目标重建为 GLB；在工作台通过六张正交 PNG＋一张等角 PNG 检查生成结果，满意才保存。图片、视频的交互分割与正式生成分开，互動暫存到期後仍能提交已确认的完整输入。Text2CAD 的**生成入口**独立定义，但任务查询、重试、审核为工作台的公共任务模块。現行 Image2CAD 與 Text2CAD 新生成皆交付七個真實 PNG 視角，以各自契約為準。

| 模块 | 负责方 | 关键交付 |
|---|---|---|
| 交互分割 | Image2CAD Service（模型团队） | 图片 mask；视频來源、追踪、Mask 疊加 MP4、16 帧自动选择 |
| 确认生成 | Workshop Backend | 队伍权限、完整输入验收、MinIO 暂存、PG Job/Attempt |
| 执行重建 | Image Worker ＋ Image2CAD | 平台授予执行权、异步回调、八个指定对象和一个私有回执 |
| 结果审核 | Workshop Backend | 七视角 PNG、保存或废弃、团队资产可见性 |

**不新增獨立隊列服務、Redis 或消息隊列。** Workbench API、Image Worker、Text Worker 為三個邏輯 AP；現行 K8s 部署範例為同一 Workbench Deployment 的三個容器，每 Pod 一組（Compose 為獨立服務），不能將邏輯 AP 數當作實際 Deployment 數；架構詳見 [8 AP 架構](Workbench_8AP_Architecture.md)。現行 PG 為 10 表／125 欄（0019），`generation_jobs` 為業務任務，`job_execute_log` 每行一次正式 attempt，`job_runtime_config` 管活躍名額與 admission；`common_configs` 管有限退避，不新增分發表、不使用歷史滾動速率窗口或 provider_protocol 欄位。Image2CAD、Text2CAD、Render 仍為獨立服務，現行 runtime 僅 callback_v24，正式服務需聯合驗收。

### 1.2 HTTP、路径与调用通道

**业务接口全部 POST，禁止 GET。** 路径沿用此份 V2.1 已约定的 `/api/workbench/v1/{module}/{function}`，不在本次改接口前缀；URL 不拼业务 ID 或查询参数。Origin 不含路径，Base URL=Origin+ `/api/workbench/v1`，不可重复拼接。文档 V2.4 是契约修订号，URL v1 不变；内部 B、D 执行协议须双方同步切换；A 影片預覽路徑更換，C 路径不变；多圖片同一目標模式使用既有 image/segment 與 job/create，不新增 API；C 增加 iso 预览枚举与可用视角元数据，2026-12-28 視頻 job/create 的 selection 改用 propagationId。不得混用 V2.3 provider receipt 与 V2.4 callback。

| 通道 | 调用关系 | 认证与网络边界 |
|---|---|---|
| A（5 个） | 浏览器 → 官网同源网关 → Image2CAD 交互接口 | OAuth2 Proxy 登入＋前端公開 A-only X-API-Key；video/* 另核驗代理注入簽署 ID token 及 owner |
| B（1 个） | Image Worker → Image2CAD execute | 固定私網路由，X-API-Key（WORKSHOP_INTERNAL_API_KEY）；不轉發瀏覽器 Bearer |
| C（6 个） | 浏览器 → 官网同源网关 → Workshop Backend | 必填 Authorization: Bearer <token>；由可信身份解析真实操作者及队伍 |
| D（1 个） | Image2CAD → Workshop 内部 job/callback | 固定私網 Origin；X-API-Key（WORKSHOP_INTERNAL_API_KEY）+ X-Provider-Source: image_video |

開發、測試、正式環境分別配置固定 HTTPS Origin、MinIO bucket 與部署設定。內部業務 API 一律使用 HTTP header `X-API-Key`，不使用 WORKER_TOKEN／服務 Bearer，也不以來源 IP/CIDR 作為應用認證。環境變數 `WORKSHOP_ENV=production`（預設）時，密鑰須符合 ASCII `[A-Za-z0-9_-]{32,512}`，正式環境僅有兩個互不相同的值：WORKSHOP_INTERNAL_API_KEY（私網服務共用）與 IMAGE_CAD_BROWSER_API_KEY（公開 A-only）。只有明確 WORKSHOP_ENV=development 才各自允許專屬測試值 test-internal、test-browser 或強密鑰；禁止互換或使用其他弱值。正式密鑰由 Vault 同步的 Kubernetes Secret 或核准的秘密注入機制提供，僅以 secretKeyRef 等引用；不寫入 YAML、公開環境配置、瀏覽器、URL 或日誌。HTTP TLS、固定 Origin、精確路由、NetworkPolicy 與官網身份驗證保持不變。密鑰輪換須在受控維護窗口暫停新任務、排空與協調雙端同時更新後恢復，不聲稱支援雙密鑰重疊。健康探針維持私網、不要求業務密鑰。

通道 A：公司官網使用既有 OAuth2 Proxy 登入與路由 ACL，五個公開 Image2CAD 互動路徑經核准的 prefix 直接代理至 Image2CAD（不經 Workshop Backend，也不新增 relay）。前端從公開部署設定取得專用 A-only `IMAGE_CAD_BROWSER_API_KEY`，在五個 A 請求附 `X-API-Key`；這是瀏覽器可見的公開應用識別值，不是秘密或獨立使用者認證，不得與內部 WORKSHOP_INTERNAL_API_KEY 重用。正式環境由部署端以 IMAGE_CAD_BROWSER_API_KEY 注入公開 runtime window.workshopDeployment.imageCadBrowserApiKey；VITE_IMAGE_CAD_BROWSER_API_KEY 僅限 development fallback。正式未配置不採 fallback；明確 development 可用 test-browser。Image2CAD 僅允許此 key 訪問五個 A 互動路由，不得憑其執行 reconstruct/execute、legacy receipt 或 Workshop callback。OAuth2 Proxy 真實登入/ACL 才是身份邊界；C 路由僅使用同源 Cookie，由 OAuth2 Proxy 注入正式 Bearer，Workshop API 仍驗證。前端不取得或輸入 Bearer。部署端須避免記錄 Authorization、各服務 X-API-Key 與 videoId，公司 OAuth2 Proxy 可能轉發 Authorization 與 Cookie；Image2CAD 圖片 A 路由忽略 Authorization/Cookie；視頻 A 路由必須驗證代理注入的簽署 ID token（issuer、audience、signature、exp、sub），不使用原 Cookie；不記錄／轉發兩者，私網路由仍拒絕瀏覽器授權標頭。正式 Web 僅提供靜態資源；OAuth2 Proxy 直接路由 A，本機隔離合成環境亦使用 OAuth2 Proxy + Dex 驗證。A 維持精確白名單、受控訪問者與 IP/會話限速、大小/併發/計算預算；同源/Origin 不是身份。videoId 為 128-bit 以上 CSPRNG 來源標識，必須與已驗證 owner 綁定，不能只憑 ID 授權，僅由 body 傳遞，不猜測、快取或日誌洩漏。通道 B：Worker 使用 IMAGE_CAD_URL 固定私網 HTTPS origin，向私網 provider 業務操作注入共用 WORKSHOP_INTERNAL_API_KEY。

共享 D 回呼必須同時提供 `X-Provider-Source: image_video` 或 `text` 及共同私網密鑰 X-API-Key（WORKSHOP_INTERNAL_API_KEY）。以常數時間核驗共同密鑰，另核驗來源列舉；共同密鑰不識別個別服務，缺失、重複、無效的密鑰或來源回統一 HTTP 403，不解析或執行業務；之後依已驗證來源 wire schema 與 PG 鎖 global→source→job 核對實際 attempt.source_type。不可用 requestId/dispatchId/executionId、Origin、自報來源或源 IP 代替認證。回呼拒絕瀏覽器 Bearer、Cookie、Origin、使用者身份標頭；不信任來源 IP／轉發標頭作為認證，公共 gateway 精確拒絕 D、execute、PromptCheck 與 Render；不使用 /api/workbench/v1/job/* public wildcard。

通道 C 維持官方 Authorization: Bearer 及現有 workspace scope。可選 X-Workspace-Id 僅選擇已授權範圍，無唯一或官網權威預設隊伍則業務422要求選擇；未授權 ID 禁止 fallback。真實 Admin 可明確指定有效隊伍跨隊讀取、保存與生成，保留實際 NT，不得代替成員報名。所有 A/B/C/D 回應 no-store。正式開啟前須聯調真實網關隔離、密鑰注入、直接訪問拒絕、偽造／錯誤密鑰、跨來源回呼拒絕、DoS 與計算配額。

### 1.3 序列化／幂等／传输

- JSON UTF-8、lowerCamelCase、大小写敏感，拒绝未声明字段、错误类型、重复 JSON key、超长值和 NaN/Infinity。JSON 语法损坏属于 HTTP 400（现行实现应返回 HTTP 400），格式正确但业务字段不合法属于 HTTP 200 code=422；同权限域幂等冲突和状态冲突均为 HTTP 200 code=409。可选字段无值省略，只有失败 envelope 的 data 固定 null。时间 UTC RFC3339（Z）。
- multipart/form-data 的 file 传真实二进制，不是路径字符串；只有多圖片變體可重複 file part，順序與 selection.views 一一對應；selection 为 `application/json` 分段，元数据先于 file 以便发现错误时停止写。浏览器 FormData 自动生成 boundary，不手工设置。示例 @filename 仅表示文件分段。本地模型例使用 uuidv4 幂等 ID；执行编号也是平台生成的 uuidv4，查询沿用。
- 同一操作的 requestId 保持不变，真正新操作换值；不同内容同 ID 返回 HTTP 200 + 业务 code=409，不允许偷偷换号重投。名称先 trim/NFC，再检查非空、长度与系统前缀；存储键从不采用名称。視頻 upload 按 owner+requestId 及實際媒體 SHA 去重；propagate 按 owner+videoId+requestId 及規範 prompts 去重；segment 純計算無去重表；preview 為不可變結果唯讀。相同 UUID 不同資料回409。B 按稳定执行 requestId、每次分发 dispatchId 和不可变业务摘要识别；D 按 requestId/dispatchId/executionId/事件种类及规范内容幂等；C 按 verified workspace + actor + operation + requestId。重试判断须先查原幂等结果再检查最新状态，避免合法重放被错误拒绝。
- 文件不按扩展名判断，校验真实解码、格式与大小；服务端及网关流式计数，超限立即拒绝并回收临时对象，不能只信 Content-Length。禁止跨请求共享解码缓冲无上限增长，所有服务设置连接、读取、整体处理时限。

### 1.4 统一响应、HTTP 和前端 Axios

除 job/preview 的成功 PNG 與 video/preview 的成功 MP4 外，业务处理成功或失败一律 HTTP 200 application/json，只有 code、message、data 三个顶层字段。成功 code=0、message="Success"、data=规定对象；非零失败 code、英文 message、data=null。查询失败任务本身可成功，code=0、data.phase=failed。不可将 HTTP 200 理解为生成成功。

| 层级 | 值 | 含义/前端动作 |
|---|---|---|
| HTTP 非 200 | 400/401/403/404/405/413/415/429/500/502/503/504 | Axios error 原始 message 统一 error toast；401 走登录流程；HTTP429 為原 HTTP error，互動不自動重試 |
| 业务 403/404 | 权限或不可见 | warning 后停止读取；敏感对象可统一 not found |
| 业务 409 | 版本/状态/幂等冲突 | warning，刷新详情，不用新 requestId 自动重试 |
| 业务 410 | 来源或原输入已过期 | 退出不可恢复阶段或重新选择素材 |
| 业务 422 | 参数、输入、模型、Mask 无效 | 修正后发起合适的新操作 |
| 业务 504 | 已受理的互动处理逾时 | warning，停止 loading 并保留原输入供手动重试；不自动重送 |
| 业务 429/503 | 暂不可用 | 只有 §1.4.1 所定義的互動 BUSY envelope 可由前端自動重試；其他顯示原英文 warning，不自動重送 |

Axios 拦截器：HTTP 非 200 → error，优先使用安全可显示的 HTTP response.message，否则 Axios error.message；HTTP 200 JSON code != 0 → warning，展示后端英文 message，不二次翻译（§1.4.1 的精確互動 BUSY 退避耗盡時例外，顯示一次本地語言提示）；code=0 → 解包 data。业务 403/404 不揭露对象是否存在，统一授权 scope 内查询。所有 A/B/C/D 响应 no-store；禁止 HTML、未知 MIME 或 200 非法 envelope 当作成功。preview 请求 responseType=blob，若 Content-Type=application/json 先解 Blob 再走同一规则，不能把错误 JSON 当 PNG 或 MP4。成功 PNG 或 MP4 加 Cache-Control: private, no-store、nosniff；创建/替换 Blob URL 后释放旧对象。禁止曝光原模型 Key、签名 URL 或私有凭证。业务日志仅输出 requestId、jobId、状态、时延/大小及错误码，不输出 Token、模型、点集或原片。

#### 1.4.1 互動提取 Mask BUSY 與前端退避

適用四個 POST：`/api/image2cad/v1/image/segment`、`/api/image2cad/v1/video/segment`、`/api/image2cad/v1/video/propagate`、`/api/image2cad/v1/video/preview`（已發布預覽 MP4 的唯讀串流）。單 Pod 的分割、追蹤、MP4 讀取資源或共享計算預算暫滿時，模型服務須**先確認本次未受理、未啟動推理或任何寫入**，不無界排隊，快速回 HTTP 200 application/json：

```json
{
  "code": 429,
  "message": "Image2CAD busy.",
  "data": null
}
```

此 envelope 為唯一可自動重試的互動 BUSY 訊號，`message` 為固定英文契約值，不能改成動態文案或額外 data 欄位。不是 HTTP429，也不是正式生成的 execute `code=0,data.state=busy`。

| 情況 | 前端處理 |
|---|---|
| 第一次 → BUSY | 保留原請求完整快照及原 requestId（如接口具有），保持既有處理中動畫；10 秒 + 0–250ms 隨機 jitter 後發第一次重試 |
| 重試1 → BUSY | 20 秒 + 0–250ms jitter 後重試2 |
| 重試2 → BUSY | 30 秒 + 0–250ms jitter 後重試3 |
| 重試3 → BUSY | 停止，不再自動發送，解除 loading；只顯示一次本地語言 warning「目前服務忙碌，請稍後再試。」；保留素材／點選，使用者可手動再試 |
| 任一次成功 | 立即停止退避，按原流程顯示結果；無 BUSY warning |
| 任一次其他錯誤 | 立即停止；HTTP 非200 / timeout / 斷線使用原 error，其他業務 code 或非精確 BUSY 訊號使用原 warning，不自行重試 |

最多 4 次 HTTP 嘗試（初次 + 3 次重試），每一重試延遲獨立 jitter，預設共等待約 60–60.75 秒，另計實際請求耗時。不得在 Axios 通用攔截器對所有 429／503 自動重試；僅此四個操作的精確 BUSY 在重試期間抑制 warning，最終仍 BUSY 一次性提示。重試前確認原操作及 AbortSignal 有效；切換圖片／影片、修改點選、離頁、取消時立即停止尚未發出的退避重試，丟棄過時回應。前端保留本次不可變 file/points/prompts/videoId/propagationId 及 requestId（如接口具有）；重送不修改 payload 或產生新 requestId。Segment 無 requestId 的純計算依既有契約重送相同快照。

互動退避設定由 Workbench PG `common_configs.workbench_policy.interactive_retry_base_seconds`（預設10）經 `access/context` 回傳控制，線性 base × 重試次數，保留 0–250ms jitter；獨立於正式 job 派發重試設定。

`video/upload`、`job/create`、其他 Workbench/Text2CAD/Render 接口均不適用此自動重試；正式生成的 Worker BUSY 流程、PG 任務計數、retry/dispatch/attempt 一律不變。互動 BUSY 不建立任務、無 PG 寫入、不加入自動 Job 重試。模型端應將互動與生成的容量限制分開並在共享 GPU 使用時尊重實際容量，拒絕未受理的互動請求，而不干擾已受理正式任務。部署需實測真實多 Pod 的忙碌與錯誤分流；此文件規範並不等於模型端已完成。

### 1.5 初始资源与超时预算

標註前端提供保留點、排除點、擦除、撤銷、重做及清空；本地草稿不得靜默截斷。現行 Provider 64 點／64 幀是待移除的舊 wire 邊界，送出前如超出則明確告知並保留點位。待同事服務以實際需求及 payload/推理資源測試完成，雙端再取消任意點數上限；不可把前端放寬誤認為 Provider 已驗收。

以下是**拟定的可执行初始预算**，发布时与模型部署环境、Render 接收上限、网关实测共同确认；不是已测吞吐承诺。二进制字节上限按未压缩请求/响应计，避免 gzip 绕过。

| 对象 | 初始上限/行为 |
|---|---|
| 图片 | JPEG/PNG；Workbench 目前 DB 業務上限預設每張 10 MB（10,000,000 bytes，單圖與多圖），Image2CAD A 直連及後端固定安全上限20 MB（20,000,000 bytes）；校正後寬高各≤8192、每張≤16,777,216 pixels；多圖預設 2–16 張、合計104,857,600 bytes，絕對 aggregate 原件100 MiB（104,857,600 bytes）；metadata、mask 及 ZIP 包裝開銷獨立 |
| 视频 | MP4/WebM，Workbench DB 預設200 MB（200,000,000 bytes），可下調；Provider A 固定安全上限200,000,000 bytes；DB `video_max_seconds` 預設180，可下調；Provider A 實際解碼及最後 PTS 的安全上限180s，不能依賴前端 metadata；拒绝不可解码、实际帧无稳定尺寸/单调时间轴；初始最多 18,000 显示帧、总时长≤180s、所有帧累计解码面积≤12,000,000,000 像素（稳定尺寸 width×height×实际帧数）；upload 元数据 JSON 总量≤1 MiB；可按环境下调。逐帧预算、墙钟超时与同步解码并发/内存上限独立设置，任何上限触达即终止；禁止把所有帧解码到 heap |
| 单 Mask | 原尺寸 8-bit 灰度 PNG，解码 PNG 文件≤2 MiB；标准 Base64 最大 2,796,204 chars |
| 视频传播 | 完整 16 組 selected 原尺寸影格＋mask；單張影格 JPEG/PNG ≤2 MiB、合計影格 ≤32 MiB；每個 mask ≤2 MiB、合計 mask ≤32 MiB；JSON 含 Base64/metadata 上限96 MiB。失敗不得部分提交；不足有效幀返回 canGenerate=false，超硬上限業務422 |
| 影片預覽 | H.264/yuv420p MP4，≤1280×720 且保持寬高比，≤180s、≤32 MiB；降解析度僅影響預覽 |
| job/create multipart | 整体≤250,000,000 bytes；先验元数据、后流式接收 file，禁止堆积到 Python heap。初始 API 每 Pod 同时最多2个上传处理，拒绝排满时 HTTP429/503；实际容量测试后调参 |
| 输出 GLB | 生产候选保持 32 MiB。2026-12-23 实测静态 GLB 原始 150 万面在互动画面可安全降至 100 万面预算内；AI 返回 GLB 校验最多 150 万三角面、单 accessor 450 万、合计 700 万、纹理像素 3200 万。原始模型保留；精确单模型上限仍 100 万面，精确场景 150 万面。约 40 MB 单例诊断不构成 48 MiB 正式放行，禁止盲目提高限制 |
| 七视角 PNG | 每張 ≤8 MiB、單幀靜態 PNG，合法色彩模式及寬高均可，512×360 僅建議輸出；安全解碼沿用 Gallery 既有每軸 ≤8192、總像素 ≤16,777,216，CRC／IEND／完整解碼檢查；禁止 APNG、外部模型資料。 |
| 视频來源 | 固定 60 min 可配置有效期（以 expiresAt 爲準）；不續期、不設公開 close；到期後安全延遲清理；活躍來源／操作量嚴格有界 |
| 图片／影片分割 | Image2CAD 已受理后的实际处理上限 **120s（2min）**；`IMAGE_CAD_SEGMENT_TIMEOUT_SECONDS=120`，Gateway 至少155s、前端默认165s |
| 影片传播 | 已受理后的实际处理上限 **120s（2min）**；`IMAGE_CAD_PROPAGATE_TIMEOUT_SECONDS=120`，Gateway 至少155s、前端默认165s |
| GLB 生成 | 单图、多图、影片影格共用 **600s（10min）**；`IMAGE_CAD_GENERATION_TIMEOUT_SECONDS=600`，从 claim 正向授权后启动处理计时，排队／BUSY／分发等待不计；非同步 execute HTTP 仍是短请求 |
| Worker | 全域、类别、每 Worker 活跃名额以及分发速率按 PG runtime config 热调；4 Pod/4 并发与 V2.3 默认种子只是示例，并非部署约束。execute 短请求当前整体 40s、connect 5s，PG 分发授权窗口 45s；busy 默认 30/60/90s 线性退避（无 jitter）；Worker lease 240s／heartbeat30s；仅异常回执对账（Image2CAD 默认授权后 10min，Text 沿用 15min；每 60s），未知已授权任務只在固定期限與寬限內保留平台名額。详细配置及边界见第6节 |
| 用户轮询 | 任务中心有活动任务时每60s；详情5s（需要时）；离页、不可见、请求仍在途或全部终态时停止/降频。只查 PG，不触发 AI |

**處理與傳輸分開計時（2026-12-29）：** 三項秒數皆為 Image2CAD Service 部署設定，分割含單圖／多圖每張／影片焦點幀。互動操作無服務端排隊；容量不足先回精確 BUSY，前端最多退避重試三次，不扣處理時間。受理開始以單調時鐘控制牆鐘期限，超限停止計算／清理 request-local session，不發布部分結果；HTTP 200 `{"code":504,"message":"Image2CAD processing timed out.","data":null}`，不再自動重送。前端部署同名分割／傳播環境值（Vite 開發用 VITE_ 前綴）＋45s 傳輸裕量；正式 OAuth2 Gateway 至少處理值＋35s，獨立 upload/preview 不改。隔離 fixture Gateway 共用路由取 max(180s, 兩者處理值＋35s)。處理期限1–900s，生成期限1–3600s。GLB 生成期限由實際 Image2CAD Provider 在取得 claim 授權後控制；達600s 必須確認推理及後續寫入已停止，再走既有 failed callback/terminal receipt，errorCode=GENERATION_TIMEOUT。GLB 生成停止後的七視角／上傳交付與驗證有獨立既有資源及時限，不計入 GLB 處理。Workbench API/Worker 使用相同生成配置，首輪對帳到期時間不超過該期限（Worker 依輪詢間隔處理），running callback 不重設時鐘；第一次截止尚無有效終態時僅保留平台名額至固定 60 秒寬限；最終對帳仍缺有效 receipt，平台原子標 failed 並釋放邏輯名額，禁止自動重派已授權的執行。Provider 即使未能立即停止舊推理，仍必須維持真實本地槽位並拒絕新超量請求（BUSY）；用戶可手動重試新 attempt，不沿用舊輸出路徑。公司實際模型端必須同步落實這三個硬截止，不新增接口或 PG 欄位。

### 1.6 上传缓冲、部署资源与发布前验收

每请求原件/结构化 selection 与 HTTP multipart parser 的额外占用均必须计入限制。建议先做流式 spoolfile，文件部分只保留有限小缓冲（例如每流 1 MiB），大文件使用专用磁盘 emptyDir 而非内存；原件写入前先验证元数据与队伍，逐 chunk hash/计数后再解析，解码也有界。以 2 个上传/Pod、请求最大 250 MB 估计，最少原始缓冲约 500 MB；考虑解码临时文件、副本、清理重启释放及安全余量，初始专用临时空间 ≥1 GiB/Pod（现有 128 MiB /tmp 不足），最终以实测磁盘峰值重新配置；所有其他服务对解码缓存分别限制。必须独立限制 multipart field bytes/数量、头长度、并发与总临时字节。空间不足或达到并发上限时在创建 attempt 之前拒绝，不泄露上游异常；清理失败要监控。服务器实际支持的媒体容量取网关、API、模型与 Render 所有真实限额的最小可验值，不能只调一个上限。

### 1.7 时间、坐标和输入完整性

图片方向经 EXIF 校正；归一化 x/y 基于校正后有效像素矩形，原点左上，0≤x,y≤1，至少一个正点，完整点集。二值 mask 背景 0、目标 255，不含原图内容。实际 PNG 完整解码并验证像素值及尺寸，生成 mask 必须非空，预览追踪丢失允许全黑。

视频使用同一确定的显示顺序及相对首帧的 PTS 微秒，VFR 不依赖 FPS。服务端与浏览器以同一可见视频轨、应用容器 edit list/方向之后的真实展示顺序为准，减去双方首个实际展示样本 PTS；浏览器 seek 后需等待实际帧展示并以时间轴映射，不能用 seek 请求时间冒充显示时间。正式联调必须覆盖文件非零起始 PTS、edit list、VFR、浏览器与解码器视图方向一致。Provider 驗證原片真實解碼、方向、全部時間軸及 16 個選定來源幀（非疊加畫面）；前端須將每幀影像與 mask、時間戳按當前 prompt 快照及 propagationId 一起凍結，並比對 upload 回傳的尺寸及 PTS。正式 Workbench 不接收原影片，僅對每個實際影格位元組 SHA、圖像格式、尺寸、非空二值 mask、數量、嚴格升序 frameIndex 與 PTS 驗證，並依當前 DBA 秒數核對最後選定 PTS；不可宣稱重驗原片實際總時長／完整時間軸或模型語義來源。propagationId 僅識別結果，不是簽署來源證明。用戶換素材或改點須使舊結果失效。完整 16 組影格與 mask 已收齊且相應帶遮罩 MP4 預覽可播放、使用者確認後，正式提交不再依賴 Provider 暫存有效期。

**視頻互動跨 Pod（2026-12-29，現行設計；正式模型端尚未聯調）：** K8s Service 普通分流可能讓任何 Pod 處理每次 API。直接把完整 prompt 快照交給當次執行者，Provider 只保留不可變原片及不可變傳播結果，不維護最新 revision、可變選取狀態、跨請求 GPU session 或跨 Pod 鎖。影片只需四個 POST；內部推理 session 在每個請求的 finally 關閉。

#### 1.7.1 Pipeline

| 呼叫 | 任意 Pod | 讀寫共用 MinIO |
|---|---|---|
| upload | Pod A 驗證登入、串流解碼 | 不可變來源、PTS／尺寸／模型配置，返回 videoId 與固定 expiresAt |
| segment | Pod B 讀 videoId＋完整 prompts＋焦點 | 純計算、返回單幀 mask，無狀態寫入 |
| propagate | Pod C 讀同一來源及完整 prompts | 重建追蹤器、雙向傳播、編碼疊加 MP4；選出實際解碼來源影格（不含疊加）配對 mask；完整結果後發布 propagationId 和 selected |
| preview | Pod D 讀 videoId＋propagationId | 唯讀已發布 MP4，不再次推理；使用者直接播放確認 |

```mermaid
sequenceDiagram
    participant F as 前端（完整點選快照）
    participant A as Image2CAD Pod A
    participant B as Image2CAD Pod B
    participant C as Image2CAD Pod C
    participant D as Image2CAD Pod D
    participant M as 私有 MinIO 暫存
    F->>A: upload (file, requestId)
    A->>M: 原片 + 不可變來源資訊
    A-->>F: videoId, PTS, expiresAt
    F->>B: segment (videoId, frameIndex, prompts)
    B->>M: 取原片
    B-->>F: 焦點幀 mask
    F->>C: propagate (videoId, prompts, requestId)
    C->>M: 取原片、寫 MP4 及16組影格/遮罩、條件發布結果
    C-->>F: propagationId + 16 frame/mask pairs / reason
    F->>D: preview (videoId, propagationId)
    D->>M: 精確讀取已發布 MP4
    D-->>F: video/mp4
    Note over F: 完整影格/遮罩+預覽可播放、使用者確認後才可正式生成
```

#### 1.7.2 共用資料、登入與不可變發布

- 模型服務使用自己的私有暫存 bucket 或隔離 prefix；例如 `video-sources/{videoId}/source`，不可變 source manifest 含 owner（已驗證 issuer + sub）、原片 key、真實 PTS、尺寸、固定到期 UTC、解碼／模型配置版本及必要的媒體摘要。來源 ID 不含使用者資料；不向瀏覽器暴露 bucket/key、連線憑證和 presigned URL。原片僅用於 SAM3 前置分割／傳播，從不經 Workbench；正式生成使用已取得的 16 組原尺寸實際影格（JPEG/PNG）及 mask，不傳整段影片。
- 所有 video 路徑須驗證代理注入的簽署 ID token（issuer、audience、signature、exp、sub），在每次讀寫核對 source owner；OAuth2 Proxy 必須剝除瀏覽器自帶身份標頭、覆寫代理 token，私網 provider 不對外開放。公開 A-only key 不是身分。跨 owner 不揭露資源存在。圖片分割無持久來源，保持原 A 規則。缺失／不合法身分回 HTTP403；token 不記錄、不轉發。
- upload 的 owner+requestId 對映以條件 create 發布；同 ID 同 bytes 重播，異內容 409，已過期410。segment 直接使用來源與完整快照，無 requestId／objectId／revision，計算失敗重做即可。propagate 以 owner+videoId+requestId 去重，快照內容固定，完整結果 manifest 才是唯一公開結果。先寫唯一候選目錄（例如隨機 runId），完整核驗輸出後用條件 create (`If-None-Match: *`) 發布不可變 manifest，含 propagationId、原片綁定、規範 prompts 摘要、16 selected 實際影格及 mask 的有界不可變資料／失敗 reason、MP4 key/大小/完整性摘要。競爭者讀唯一已提交 manifest：同內容回原結果、不同內容409；ACK 遺失重試不再重算成功結果。無需可變 state、lease、fence 或跨 Pod latest revision。重複未發布的純計算可在故障時發生，須受資源限制，不能假稱 exactly-once inference。
- 實際部署 MinIO 須驗證 `If-None-Match: *` 條件建立、同 key 競爭只有一方成功、跨 Pod read-after-create、ACK 遺失及暫時斷線。不得以 HEAD 再無條件 PUT 替代。若底層不支援此語義，先補最小原子 create 機制再上線，不使用 sticky routing 或 Pod local authority。源影片、結果、receipt 一概不可覆寫。metadata 缺失／未發布結果不能讀，MinIO 暫時不可用回 503，不能誤報 410。結果與 manifest 讀取須按 videoId+owner+propagationId 綁定。
- 前端保存完整 `prompts`：現行同事 Provider 協議最多 64 個幀，依 frameIndex 升序且唯一，每幀 1–64 點且含正點；同幀修改完整取代，清除某幀便從下一快照移除；segment 焦點必在快照。按本地編輯序號及 AbortSignal 丟棄遲到結果。修改點集、來源或關閉頁面使舊 selection 不可提交；模型端無需刪改其他不可變結果。現在的各幀點選均要求至少一正點，與 UI 一致。
- 任一 Pod 以原片＋完整提示按 source 固定模型／解碼版本重建 SAM3 推理狀態，request-local 初始化、按固定順序重播 prompts、在 finally 關閉 SAM3 內部 session，不再依賴上一次 segment 的 Python GPU predictor。禁止 pickle／CUDA context 或 GPU tensor 序列化；磁碟只作有界快取。預算內同步返回 propagate（服務120s、Gateway 至少155s、前端165s），繁忙依 §1.4.1 精確 BUSY 訊號自動退避；逾時只提示使用者，手動重試沿用同一 requestId，已發布結果直接返回；不新增 polling API。模型推理不能超出操作期限，並限制每 Pod 並發、總儲存及每 owner 操作配額。
- 追蹤按真實 PTS 逐幀產生疊加 MP4（顯示可降解析度，選定原尺寸不變），不保留所有逐幀 PNG。成功只發布有界可播放 MP4 ＋16 組選定實際解碼來源影格（8-bit RGB PNG 或 3-channel JPEG，無疊加、無 alpha/透明色/動畫 PNG，校正方向，≤2MiB/張，合計≤32MiB）及原尺寸8-bit灰度二值非空 mask（每張≤2MiB，合計≤32MiB）。JPEG 可壓縮但不可任意縮放；超上限無法輸出時明確失敗。每圖尺寸各軸≤8192且像素≤16,777,216，完整原影片 frameCount × width × height ≤12,000,000,000 解碼像素安全限額，逐張驗證、限並發；JSON 含64MiB二進位資料的 Base64 上限及 metadata 為 96MiB；MP4 ≤32MiB，禁止整包掃描、無界 append 或所有幀塞入 JSON。`canGenerate=false` 仍須有預覽 MP4，但 selected=[]、reasonCode 必填；真正推理／編碼／存儲失敗回非零，不發布結果。容量未受理回 BUSY，儲存故障503，超硬上限422。
- 固定有效期60 min（返回 expiresAt），不以任意 keepalive 延長、不設公開 close。到期邏輯上立即不可讀；剩餘期限不足當次操作的硬上限時拒絕新計算，長作業發布及返回前重新檢查 owner、expiry。到期後等待大於最大操作期限的安全期才回收（MinIO lifecycle 日級物理解刪可接受）；不可再次發布過期來源；短期去重 receipts 覆蓋約定重試窗口，清理失敗／孤兒候選由私有 bucket lifecycle 保底。絕不可刪除 Workbench 正式生成資料。
- 正式 job/create 的 VideoSelection 為 `{propagationId,width,height,frameCount,views:[{frameIndex,ptsUs,mediaSha256,maskBase64}]}`，無頂層 mediaSha256；正好16個重複 `file` parts，順序對應 views，每張實際來源影格 bytes 直接提交；不使用瀏覽器截圖、疊加畫面、客戶端 ZIP 或 MP4。檔案 JPEG/PNG 各≤2MiB、合計≤32MiB，逐張真實解碼；每一 view SHA、尺寸、非空二值 PNG mask、frameIndex/PTS 與嚴格升序、範圍均驗證。不同時間的畫面可偶然有相同像素（不同幀序／PTS），不是多照片模式的重複圖拒絕規則。重新讀取目前 DB 政策，驗證最後選定 PTS 不超過 video_max_seconds；完整原片的大小、總時長與真實 PTS 由 Provider upload/track 及前端預檢，Workbench 不再重解碼 MP4。Backend 服務端產生固定次序 ZIP_STORED `source.zip`，選區持久 JSON 的 views 各新增 fileName；B execute、D callback 外層不變，Worker 只傳新 ZIP/selection 的 MinIO keys 及 SHA。不查 Provider 暫存；不新增 PG 表／欄位，video 不依賴多照片能力 flag。上線前協調排空舊 video uploads、queued、running、verification，Provider/API/Web 同版切換；新 job 拒絕舊 MP4／masks selection，歷史不改寫，舊 MP4 不得派送至新執行器或重新提交。
- UI 保留：選圖、打點、圖分割只存瀏覽器；影片選擇後自動準備、保留可播放的原片，暫停於實際顯示幀直接標記，無需另按抽幀或選幀；依實際 PTS 對齊。影片 source 於 upload 成功起有同一固定60min（以 expiresAt），分割、傳播、預覽取得前均顯示餘時，瀏覽器倒數為提示不會中止正在進行的請求。過期且尚未取得完整資料提示使用原片重新準備，服務端410為權威；取得全部16組配對並播放/確認預覽後停止倒數，正式提交不需 Provider 暫存，無第二次 TTL。切換模式有確認提示，不確認不得清除；確認/離頁/重整取消在途請求、清除草稿及 revoke URL。未正式提交無 Workbench 持久資料。
- 正式 job/create 後持久來源 ZIP 及 mask selection 只作工作輸入，依現行 GC；成功候選資產保存實際投入生成的圖片及最終 mask 配對，關頁不取消已送出任務；成功未決定採納／廢棄的 pending_review 持續保存候選模型、七視角及完整來源，供下次續用，不自動廢棄。資產來源獨立提交後，正式 job 輸入 ZIP／selection 依既有每日 GC 安全期清理；失敗仍可重試期間保留必要輸入。採納後長期保存，明確廢棄依既有 retention，邏輯刪除保留。詳見 PG J5A；不保存原影片、全時序 mask、未確認 mask、傳播預覽或 PromptCheck 對話。

#### 各階段離開／中斷與資產保留

| 使用者停止階段 | 資料留存／清理 | 使用者提示與續用 |
|---|---|---|
| Image 選圖、打點、已分割／多圖尚未確認 | 只在目前頁面記憶；無 Workbench PG/MinIO 草稿，無待清理 Job | 離頁／切換會失去未提交內容；切換先確認，留在本頁仍可續用 |
| Video 選片尚未 upload | 本地草稿，無 Provider 或 Workbench 持久資料 | 同上 |
| Video upload、segment、propagate 在途／失敗／結果未完整或預覽不可播放 | Provider 原片、已發布結果、預覽在同一 expiresAt（60 分鐘），失敗孤兒於安全期後清理；Workbench 無草稿 | 倒數提示剩餘可用時間；精確 BUSY 三次退避，逾時仍可同 requestId 重試；410 或已過期且不完整則重新準備 |
| Video 完整16組已接收且可播放遮罩預覽／確認中 | 前端本頁獨立資料；Provider 即使原片到期也不影響已完整資料 | 不再有第二個一小時限額，確認後可直接送出；離頁草稿不保留 |
| 任何正式生成已入隊、執行中 | Workbench PG Job＋正式輸入，關頁不取消；依狀態／安全期限保護必要 keys，不依 Provider TTL | Job 列表可回來查進度、失敗可在既有窗口重試 |
| 成功待檢視 pending_review（尚未按保存／廢棄） | 候選模型、預覽及精確來源配對持續保留；來源原子確認後中間 job 輸入可依既有每日 GC 清理 | 可回到任務繼續檢視／保存，不新增自動棄置 TTL |
| 正式採納保存／邏輯刪除；或明確廢棄 | 已保存（含軟刪）來源／模型／預覽長期保留；明確 discarded 候選按既有90日與安全期、失敗／中間物件按既有政策清除 | 已採納不因清理失去原始來源；一般使用者仍遵循邏輯刪除與隊伍權限 |

#### 1.7.3 真實部署必驗

1. upload A、segment B、propagate C、preview D；停止或重啟 A 或 B 不影響其他 Pod；切換 model/decode 版本須支援 source 所記版本或在升級前排空／過期。
2. 在 upload／propagate 物件寫入前後、manifest 提交前後故障；同 requestId 同內容返回同一結果，異內容 409；同 key 並發只有一份可讀結果；未提交候選不可讀；存儲暫時不可用 503。
3. 多組不同 prompts 同時傳播，各 propagationId 不可變、互不覆蓋；前端快速修改／清除／切換素材後丟棄遲到回應；cross-owner、偽造身份、缺 token 與錯 ID 都不得讀取他人來源。
4. 固定 expire 與在途推理競爭、回收失敗／重啟：不可讓已過期來源復活；已確認的正式 job/Create 不依賴互動暫存，16 張實際影格與配對 mask 校驗照常；不需 Provider 連線。
5. 真實 VFR、非零起始 PTS、edit list、方向、長片、不同解析度、追蹤丟失、MP4 解碼／大小／時間軸／編碼失敗、selected 不足及資源壓力。實測各 Pod CPU/GPU/Memory/MinIO 容量、延遲；此文件與合成測試不代表真實模型服務已驗證。


#### 1.7.4 同一物體、多張圖片（平台標準能力；實際 Provider 仍需聯合驗收）

使用者可選 2–16 張同一物體不同角度的 JPEG/PNG（非不同物體，不是多模型）。每張獨立使用既有 `image/segment`，傳該圖片、完整正負點及自己的 requestId；只有精確的未受理 BUSY 可退避三次。圖片和 mask 結果由瀏覽器按各自不可變快照保留；單張重選或改點只失效該張結果，移除後保持其他圖片的加入順序（前端無額外重排按鈕）；不存 provider GPU/session，不增加圖片合併或批次推理端點。所有圖片均已分割並由使用者確認後，送出一次正式 `job/create`、一筆 `sourceType=image` 的 Job。不能用少數已完成結果靜默提交。

- 單圖模式完全沿用 `file`、scalar `mediaSha256`、`selection={width,height,maskBase64}`。影片改為 §1.7.2 的 16 組影格／mask；多圖模式改為 `selection={views:[{mediaSha256,width,height,maskBase64},...]}` 及重複 `file` multipart part，metadata 在所有 file 前，**無頂層 mediaSha256**；其順序必須相符，2–16 張。單／多混合、重複 file SHA、檔數不符、錯序或任一實際 SHA/格式/尺寸/二值非空 mask 不符均拒絕；使用者不可直接上傳 ZIP。
- 每張原件真實流式 SHA-256、EXIF 方向校正、格式及完整解碼校驗，校正尺寸對應其原尺寸二值非空 8-bit 灰度 PNG。業務上限由 Workbench `common_configs` 的 `workbench_policy` 四個整數 key 和兩個 MIME array 設定管理：`image_max_mb=10`（1–20）、`video_max_mb=200`（1–200）、`video_max_seconds=180`（1–180）、`multi_image_max_count=16`（2–16）；另 `image_file_types=["image/jpeg","image/png"]`、`video_file_types=["video/mp4","video/webm"]`。MB 為十進位 ×1,000,000 bytes。DB 欄位不是新 Provider API，資料庫管理員直接調整，不增加 CRUD。`access/context.data.mediaLimits={imageMaxBytes,videoMaxBytes,videoMaxSeconds,imageFileTypes,videoFileTypes,interactiveRetryBaseSeconds}` 一律提供；`features.multiImageGeneration` 一律 bool，啟用才回 `multiImageMaxImages`（DB count）、`multiImageMaxBytes=min(imageMaxBytes×count,104857600)`。預設每張10,000,000 bytes、影片200,000,000 bytes／180s、多圖16張/合計104,857,600 bytes（不可同時使用16張10MB）；前端進入生成頁先讀 context，格式與容量檢查單一來源；每種格式由 API 提供 mimeType 與 extensions，前端不另設業務上限；影片須等待瀏覽器讀取本地可識別 metadata（實際大小與有限、正值 duration），超出 videoMaxBytes/videoMaxSeconds 不送 video/upload。正式 job/create 在 Workbench 重新讀取目前 DB；圖照依圖照業務上限，影片影格依獨立硬上限與最後選定 PTS 核對 video_max_seconds；原片實際大小／時長由前置 Provider 與瀏覽器檢查，Workbench 不接收原片。Provider 不連 PG；A 單張獨立硬上限20,000,000 bytes、影片200,000,000 bytes，正式 bundle 原件總量固定硬上限100MiB，禁止靠 Provider 作業務上限。解碼面積初始≤67,108,864 pixels（硬上限134,217,728）、每張≤16,777,216 pixels；單 Mask 解碼≤2MiB、multipart/metadata/ZIP 開銷獨立。多圖為平台標準能力，無 DB 或環境變數開關；工作區寫入權限與動態媒體政策仍適用。Provider 全副本需支持既定多圖 ZIP 契約，與單圖／影片共用正式派發機制。SAM3D Objects 原生單張圖+Mask，多視角融合須模型團隊實作驗證。
- DBA 可直接更新數字配置，無須重啟或部署；下一次 context 與正式 job/create 依現行 DB 值。`0016` 種子與 `0018` DB 約束保護範圍；政策缺列、停用或異常型別時 fail-closed，不默認放行或回退較寬上限。更新其他三個 key 同樣使用 JSONB 整數（非字串），不要改 group/key 或停用。

```sql
UPDATE workbench.common_configs
SET config_value = '10'::jsonb,
    updated_at = clock_timestamp(), updated_by = '<operator_nt>'
WHERE config_group = 'workbench_policy' AND config_key = 'image_max_mb';
-- 同樣方式設定 video_max_mb=200、video_max_seconds=180、multi_image_max_count=16。
```

- Workbench 於同一 upload owner/fence 操作內建立**服務端生成、固定順序、固定時間戳、ZIP_STORED** 的乾淨 `source.zip`，成員按零基索引命名 `000.jpg` / `001.png` 等（由實際 JPEG/PNG 格式決定，不依賴客戶端文件名）且只包含原始圖片 bytes，不轉碼或漏掉原件；禁止額外檔案、路徑、重名、壓縮 bomb。保存 `selection.json` 中每個 views 元素新增 `fileName`，單項示意 `{"fileName":"000.jpg","mediaSha256":"…","width":1024,"height":768,"maskBase64":"…"}`。每張實測 SHA 與檔名、mask 綁定，順序固定。`input.mediaKey` 指向完整私有 ZIP，`input.mediaSha256` 為實際 ZIP bytes SHA-256；`selectionSha256` 仍是實際持久 JSON bytes SHA-256。既有 execute/callback outer wire、attempt、output keys、七視角及 job 狀態不變。不加 PG 表、不建立子任務或 per-photo attempt。
- 重送同 requestId 相同 ordered file hashes/selection 返回同 Job；不同順序/內容回409，不能用同一 requestId 偷換素材。確認全部檔案、ZIP、selection 完整持久化且 owner/fence 仍有效才原子入隊；失敗/到期仍按舊未引用候選清理、已完成對象保留與重試機制，不發布部分輸入。模型端只有拿到原先 claim 的正式執行權才能讀完整 ZIP，先驗 archive SHA，再逐一驗證固定檔名、成員數、總大小、實際檔案 SHA/尺寸與 mask，逐張解碼／融合；不能用選第一張或無聲忽略其他張的方式交付成功。


## 2. 完整状态与时序

### 2.1 浏览器到生成：非同步 Callback

```mermaid
sequenceDiagram
    participant F as Browser
    participant P as Workshop API
    participant DB as PostgreSQL
    participant W as Image Worker
    participant S as Image2CAD Pod A..N
    participant M as MinIO
    alt image
        F->>S: POST image/segment
        S-->>F: width height maskBase64
    else video
        F->>S: POST video/upload
        F->>S: POST video/segment
        F->>S: POST video/propagate
        S-->>F: propagationId selected 16 frame/mask pairs or reason
        F->>S: POST video/preview
        S-->>F: video/mp4 binary
        Note over F: 播放核對並由使用者確認；不足16幀不可送出
    end
    F->>P: POST job/create (source image(s)/16 frames + selection)
    P->>M: verified source and selection
    P->>DB: queued, attempt 1
    P-->>F: JobResult queued
    W->>DB: reserve within global/source/worker limits
    W->>S: POST reconstruction/execute (requestId,dispatchId)
    alt local generation slot unavailable
        S-->>W: code0 state=busy (no claim/no work)
        W->>DB: CAS close ungranted dispatch, 30/60/90s backoff or fail (max 3 retries)
    else local slot available
        S->>P: POST job/callback event=claim
        P->>DB: atomic grant current dispatch and set 600s deadline
        P-->>S: committed grant ACK
        S-->>W: accepted (quick, no wait for generation)
        Note over S: start exactly once after grant； background GPU work
        S->>M: read verified input, run reconstruction
        opt actual GPU computation finished before delivery
            S->>P: callback delivering
            P->>DB: release logical permit, bound remaining delivery to 120s
        end
        S->>M: write GLB + seven PNG to assigned keys
        S->>M: final receipt.json conditional create
        S->>P: callback succeeded (manifest) or failed
        P->>DB: commit terminal event/release if still held
        P-->>S: committed ACK
        W->>M: verify eight original objects
        W->>DB: pending_review only after output and asset-owned source pairs verified
    end
    F->>P: POST job/list/detail (read PG)
    F->>P: POST job/preview
    F->>P: POST job/decide
```

如果 Callback 丢失：

```mermaid
sequenceDiagram
    participant S as Image2CAD
    participant P as Workshop API
    participant W as Worker reconciler
    participant DB as PG
    participant M as MinIO
    S->>M: immutable terminal receipt.json
    S-xP: callback lost or ACK lost
    S->>P: retry same event and IDs with backoff
    opt no terminal in PG at generation or delivery deadline
        W->>DB: select due unresolved granted attempt
        W->>M: GET exact assigned receiptKey (not ListBucket)
        alt valid terminal receipt
            W->>DB: same idempotent transition as callback
            W->>M: verify eight outputs if succeeded
        else missing/corrupt/unavailable
            Note over W,DB: wait until fixed deadline + 60s (not a new generation deadline)
            W->>M: GET same exact receiptKey once more
            alt valid terminal receipt
                W->>DB: same idempotent terminal transition
                W->>M: verify eight outputs if succeeded
            else still missing or invalid
                W->>DB: atomic failed, revoke grant, release logical permit
                Note over S,DB: remote physical computation may still be running
            end
        end
    end
    opt late terminal callback after platform timeout
        S->>P: callback for old execution IDs
        P->>DB: reject stale transition, keep failed state
        P->>M: delete exact old output keys within 5s budget
        Note over P,M: daily GC retries incomplete cleanup
    end
```

**重点：** Worker 的 HTTP 请求短时结束后可处理其他调度事务，逻辑 AI 名额仍由 PG 持有；没有 1:1 Worker／AI Pod 绑定。生成的执行所有权由 Workshop PG 授权，不由 K8s IP 或 Worker 内存决定。

### 2.2 分发、权威状态及名额（不是用户审核状态）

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

| 内部状态 / 事件 | AI 占用 | 定义和处理 |
|---|---|---|
| queued | 否 | 未分发或**已证明**未授权的旧分发关闭，等待 due_at。 |
| dispatching | 是（预占） | 当前 dispatchId 已保留，允许模型申请 claim；HTTP ACK 不代表生成完成。 |
| claim/granted | 是 | Workshop PG 原子指定唯一 executionId，确定授权，不能由其他 Pod 重领。模型只有收到肯定授权且在原本地执行上下文中仍持有锁，才可提交实际推理。 |
| running | 是 | 推理开始（running callback 可选；无可靠进度则不返回 progress）。 |
| delivering | 否 | 模型团队证明该任务所有需 GPU/限制计算资源的计算确已结束，实际释放本地生成锁。文件上传尚可继续。若不能明确分离计算与交付，不发 delivering，等终态再释放。 |
| succeeded/failed | 否 | 权威终态，不再计算或写入；succeeded 交付八个指定对象，failed 提供错误码且资源已经释放。已释放不重复释放。 |
| reconciling / unknown | 视原许可而定 | 观测/内部对账，不是模型可主动宣告的终态。已经授权/不能确认的僅在固定期限與寬限內保留平台名額；没有授权时可在同一数据库锁下撤销旧 dispatchId 后释放。已确认 delivering 则不会重新占用。 |
| verifying | 否 | 平台核验八件真实对象，待存储状态只在核验成功后出现。 |

终态、delivering 不可逆；失联或 Worker lease 到期**不代表 GPU 已释放**。按当前 attempt、dispatchId、executionId、事件幂等及更新状态比较执行 CAS。收到 delivering/succeeded/failed 的有效 callback 即可按权威事件释放一次名额，不要求先收到 execute accepted 或 running。正常由 provider 確認停止後終態化；無終態證據到平台固定 cutoff 則撤銷授權、標 failed 並釋放邏輯名額，不聲稱物理計算已停止。已确证的失败仍可由用户按既有 retry 创建新 attempt。运行中浏览器离开不取消生成。

### 2.3 工作台业务 phase 与并发

浏览器仍使用 V2.3 的八种公开 phase，不暴露 dispatchId、executionId、receiptKey 或内部诊断。初次上传失败 attemptNo=0 等既有语义不变：

| 公开 phase | attemptNo | 映射 |
|---|---:|---|
| uploading / upload_failed | 0 | 原件上传与完整性校验 |
| queued | ≥1 | 未开始分发；明确 BUSY 或已撤销未授权分发后的重排 |
| running | ≥1 | 正在分发、已授权运行、未知对账、交付或平台核验 |
| pending_review | ≥1 | 八件对象实际完整通过验证后 |
| failed | ≥1 | 权威执行或交付失败，或平台固定截止对账后失败；单次 HTTP 超时本身不代表物理停止 |
| saved / discarded | ≥1 | 用户审核决定，原有幂等及不可逆规则 |

**准确定义：** AI 活跃名额 = `job_execute_log.admitted_at IS NOT NULL AND released_at IS NULL`。包含 dispatching、granted、running、未确认是否受理/结束的对账，**不是 COUNT(status='running')**；delivering 或有效终态已释放，UI 仍可显示 running。Worker 领取在 PG 短事务中锁全域→类别配置，检查全域／类别及 Image Worker 配额、admission_open 和 cooldown，再 `FOR UPDATE SKIP LOCKED` 领取到期 queued，写当前 attempt 的分发 epoch、稳定不可变 execute_fingerprint。不可在 DB transaction 内调用 HTTP/MinIO。已取得 grant 的回调独立于原 Worker 的 lease，回调由任一合法 Workshop API 副本处理。配置降低时在途自然排空，不抢占；扩缩容不改变全域 cap。第6节详述实现。

### 2.4 MinIO 协议：模型团队只使用平台指定的完整键

平台配置私有 bucket、队伍/Job/Asset 归属、ASCII key。team ID 已经全局唯一，路径不再额外包含 event ID；赛事/官网权限仍由 PG 验证，实际键由平台分配，Model Service 不解析权限。input.bucket,mediaKey,selectionKey,mediaSha256,selectionSha256 明确给定；output.bucket,modelKey,views.front/back/left/right/top/bottom/iso 是八个完整、互不相同的结果 key；新增 `output.receiptKey` 为同一执行的独立私有终态回执键（在 jobs/{jobId}/attempts/{requestId}/receipt.json，和可能覆盖的资产目录分离），仍由平台完整指定，**不传 prefix、不让模型自行推导**。示例沿用 V2.1 目录形状（平台可在不改变接口字段的前提下调整）；一个 attempt 使用预先保留唯一 asset ID，重试新 attempt 新输出键，旧执行不能写新键。模型只读当次输入，输出采用 If-None-Match: * 条件创建；同键已有时必须读取实际对象并比较 SHA-256、长度、类型，完全相同才算幂等成功，否则停止并核对，绝不无条件覆盖。模型在同一已授权执行上下文内保存拟交付 manifest，部分写入可在 delivering 按原 manifest 补齐，不得无条件覆盖。成功的终态回执必须在八件已完成后以 If-None-Match:* 写在指定 receiptKey，再发成功 callback；已写的同内容重复可验 SHA 后视为幂等。失败在停止计算及所有写入后也写终态回执，再发失败 callback；若 MinIO 本身不可用，可在权威停止后直接发送 failed callback，并记录告警（若两者均失联则平台在固定截止前保留名额，最终撤销逻辑授权）。终态不再写八个结果对象。Receipt JSON 大小≤64 KiB，内容等于终态 Callback 请求体（无外层 envelope），requestId/dispatchId/executionId/event/manifest 全核对；永不将回执展示为第九个结果文件。禁止从上游任意自报 bucket/key 发起读取，仅允许已分配的私有 bucket 和键。服务凭据由部署 Secret 配置，MinIO least privilege 分离模型 input-read/output-create 与 API 管理权限；不需要则禁止模型 List/Delete，禁止写编辑候选和非 AI 保存路径，支持时 IAM 强制条件写。静态 workload 凭据可能覆盖多个 attempt，不能靠 key 字符串独立实现逐 attempt 授权；模型是可信 workload，严格按分配键校验并经平台读取验证；任意用户输入不得直接获得对象权限，凭据不进 API 请求或日志。平台读回验证 size、SHA、MIME、GLB 2.0 真实结构/资源与引用合法性（不止魔数；仅允许内嵌 BIN/bufferView，禁止外部 URI、网络/本地文件加载，结构/顶点/纹理/解码资源限制按 Render 真实加载验收）、7 PNG 完整解码及约定坐标方向；仅对象存在/ETag/上游自报 succeeded 不足以验收。相同视角内容允许在对称模型中真实相同；**八个 key 必须不同**，不能按像素哈希是否不同来判断视角正确。方向约定必须双方用同一个不对称已知模型实测。以实际 Render GLB 世界坐标为准：+X 右、+Y 上、+Z 前（Front 相机位于 +Z 侧）。GLB 原生 Y-up 保持不变；URDF ROS Z-up 到 GLB 世界采用 (x,y,z) → (x,z,-y)，仅进行一次坐标变换，禁止不同组件重复翻转。相机位置为目标中心沿下表轴方向偏移，向目标中心看、正交投影、同一尺寸边界和 padding，图像右方向为 forward×up。依据现有 renderer.ANGLES 与 camera-up 代码；上下相机的 up 均为 -Z，必须与实际编辑器标定一致。不把生成 GLB 发给浏览器。

| view | 相机所在工作台轴 | 相机 up | 图像向右对应轴 |
|---|---|---|---|
| front | +Z | +Y | +X |
| back | -Z | +Y | -X |
| left | -X | +Y | +Z |
| right | +X | +Y | -Z |
| top | +Y | -Z | +X |
| bottom | -Y | -Z | -X |
| iso | +X,+Y,+Z 等角（方向向量 (1,1,1) 归一化） | +Y 在观察平面的投影（不平行 forward） | 按 forward × up，正交、同一目标中心和边界留白 |

上传阶段临时私有数据用 requestId+digest+upload_fence 控制，未完整不得入队。Workshop 对 normalized name/sourceType/selection SHA 与媒体 SHA 计算服务端指纹；selectionSha256 是最终持久 UTF-8 JSON 的真实字节 SHA-256，不要求浏览器计算跨语言 canonical JSON；模型读取后验证字节值。浏览器声明媒体 SHA 不能替代服务器真实流式 SHA 计算。以随机 owner 和到期时间 + 单调 fence 认领上传，临时键按 jobs/{jobId}/input/{uploadFence}-{uploadOwner}/source.ext 和 selection.json 隔离；上传完成通过 PG compare-and-set 检查 owner/fence/指纹且事务提交 input、attempt=1 和 queued，失败清理仅删除该 owner 拥有且 PG 未引用的临时键。相同内容重传可复用已验证文件，但旧 owner 的提交永远无效。失败原输入默认保留权威终止后24小时，执行/unknown/收集中不得清理；核验成功后可回收原生成输入，不删除保存的模型或既有组装引用。不得通过挂起对象创建永久可见的模型版本。资产保存后的编辑覆盖与 AI 初次生成是不同操作：对同一逻辑 assetId 以及同一资产目录的 candidate/{opId}/ 中的候选整套文件（GLB 或 URDF/model、所有依赖、尺寸/关节预设、assembly 数据及七视图）先完整校验，再通过 PG 一次 compare-and-set 指针切换。旧对象在无引用且过安全期之后才回收；失败时继续只读原完整 manifest，重启可对账，用户没有历史版本，并且不会读到半套新旧文件。此处不增 Image2CAD API，编辑服务接口和资产更新协议另由工作台内部契约实现。

## 3. Image2CAD Service：6 个接口


| 编号 | POST Endpoint | 通道 | 用途 |
|---|---|---|---|
| 3.2.1 | `/api/image2cad/v1/image/segment` | A | 图片点选及修正 |
| 3.2.2 | `/api/image2cad/v1/video/upload` | A | 视频上传与初始化 |
| 3.2.3 | `/api/image2cad/v1/video/segment` | A | 视频关键帧点选及修正 |
| 3.2.4 | `/api/image2cad/v1/video/propagate` | A | 双向传播及自动选择16組影格／mask |
| 3.2.5 | `/api/image2cad/v1/video/preview` | A | 播放 Mask 疊加 MP4 |
| 3.2.6 | `/api/image2cad/v1/reconstruction/execute` | B | 快速受理；原 receipt 移除 |


### 3.2.1 · POST `/api/image2cad/v1/image/segment` · 图片点选及修正


**通道 A | multipart/form-data | OAuth2 Proxy 登入＋前端 X-API-Key（公開 A-only IMAGE_CAD_BROWSER_API_KEY）**

每次发送原图与完整正负点，单目标、无会话。浏览器按本地请求序号丢弃迟到响应。成功只返回原尺寸与 Mask，不返回画像、objectId、revision、帧号或置信度。


**互動 BUSY：** 尚未受理時可回 §1.4.1 固定 HTTP 200 envelope；本接口由前端自動退避最多三次，不送入 Job。

**请求字段**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `requestId` | string (uuid) | 是 | 调用方幂等 UUIDv4；重发同一操作保持不变 |
| `points` | string (JSON-encoded Point[]) | 是 | 项数≥1；项数≤64 |
| `file` | binary | 是 | 文件分段；示例 @xx 是文档表示，不是实际字符串 |

**请求示例**

```json
{
  "requestId": "3f837f9a-de59-460d-a899-f66be787b366",
  "points": "[{\"x\":0.2,\"y\":0.2,\"positive\":true}]",
  "file": "@part.png"
}
```

发送方式：form.append("points", JSON.stringify(points))，不可用 Blob 或带 filename 的文件 part。视频 JSON 接口不变。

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


### 3.2.2 · POST `/api/image2cad/v1/video/upload` · 视频上传与初始化


**通道 A | multipart/form-data | OAuth2 Proxy 登入＋前端 X-API-Key（公開 A-only IMAGE_CAD_BROWSER_API_KEY）**

串流接收影片、真實解碼並發布不可變來源與 PTS 記錄。framePtsUs 從首個實際顯示樣本歸一化為 0、嚴格遞增，含全部幀，末項小於 durationUs。VFR／edit list／方向以真實顯示電影軌為準。owner+requestId 同媒體重播，同 ID 不同媒體回409，已過期410。任一 Pod 處理。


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

**成功 data：`VideoSource`**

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


### 3.2.3 · POST `/api/image2cad/v1/video/segment` · 视频关键帧点选及修正

**通道 A | application/json | OAuth2 Proxy 注入並由模型端驗證 ID token ＋公開 A-only X-API-Key**

純計算：送出完整 prompts 和焦點 frameIndex；至少一個正點／每幀，最多64個關鍵幀、每幀64點，幀號唯一、升序且焦點必在其中。讀共享原片，重建快取，返回該幀 mask。無 requestId、revision、objectId 或 provider 側可變選取狀態，前端丟棄過時回應。

**互動 BUSY：** 尚未受理時可回 §1.4.1 固定 HTTP 200 envelope；本接口由前端自動退避最多三次，不送入 Job。

**請求欄位**

| 欄位 | 類型 | 必填 | 約束與說明 |
|---|---|---|---|
| `videoId` | string | 是 | 由模型服務簽發的短期不可猜測來源 ID；需同時驗證 OAuth2 本人身分，不能僅憑 ID 存取。 |
| `frameIndex` | integer | 是 | 从 0 开始的实际显示帧序号；不超出实际 frameCount；≥0；≤17999 |
| `prompts` | VideoPrompt[] | 是 | 完整點選快照，frameIndex 嚴格升序且唯一；每幀 1–64 點，至少一個正點。；項數≥1；項數≤64 |

**VideoPrompt**

| 欄位 | 類型 | 必填 | 約束與說明 |
|---|---|---|---|
| `frameIndex` | integer | 是 | 从 0 开始的实际显示帧序号；不超出实际 frameCount；≥0；≤17999 |
| `points` | Point[] | 是 | 項數≥1；項數≤64 |

**請求示例**

```json
{
  "videoId": "uM3Jr3Q_t9VbWm7dYfP94A",
  "frameIndex": 0,
  "prompts": [
    {
      "frameIndex": 0,
      "points": [
        {
          "x": 0.2,
          "y": 0.2,
          "positive": true
        }
      ]
    }
  ]
}
```

**修正示例（保留先前幀點，新增第 8 幀正／負點；同幀更新取代而非 append）**

```json
{
  "videoId": "uM3Jr3Q_t9VbWm7dYfP94A",
  "frameIndex": 8,
  "prompts": [
    {"frameIndex": 0, "points": [{"x": 0.2, "y": 0.2, "positive": true}]},
    {"frameIndex": 8, "points": [
      {"x": 0.35, "y": 0.45, "positive": true},
      {"x": 0.75, "y": 0.6, "positive": false}
    ]}
  ]
}
```

**成功 data：VideoHit**

| 欄位 | 類型 | 必填 | 約束與說明 |
|---|---|---|---|
| `width` | integer | 是 | 校正方向后的原尺寸，px；总像素不超过 16,777,216；≥1；≤8192 |
| `height` | integer | 是 | 校正方向后的原尺寸，px；总像素不超过 16,777,216；≥1；≤8192 |
| `mask` | FrameMask | 是 |  |

```json
{
  "code": 0,
  "message": "Success",
  "data": {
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

**失敗示例（HTTP 200）**

```json
{
  "code": 422,
  "message": "Invalid video prompt snapshot.",
  "data": null
}
```


### 3.2.4 · POST `/api/image2cad/v1/video/propagate` · 双向传播及自动选择16帧

**通道 A | application/json | OAuth2 Proxy 注入並由模型端驗證 ID token ＋公開 A-only X-API-Key**

提交完整 prompts 與 requestId，任一 Pod 讀原片重建追蹤；同 owner、videoId、requestId 同內容重播已發布結果，變更內容409。完整疊加 MP4、16 組原尺寸實際影格＋對應 mask 或失敗 reason、回應以不可變 propagationId 原子發布。同步預算內完成；精確 BUSY 自動退避、逾時手動重試均沿用同 requestId；只有完整 16 個有效影格＋非空 mask selected 才 canGenerate=true，反之 selected=[]、reasonCode 必填且仍可預覽。真正推理／編碼失敗回非零且不發布成功。結果不因新 prompt 被修改。

**互動 BUSY：** 尚未受理時可回 §1.4.1 固定 HTTP 200 envelope；本接口由前端自動退避最多三次，不送入 Job。

**請求欄位**

| 欄位 | 類型 | 必填 | 約束與說明 |
|---|---|---|---|
| `requestId` | string (uuid) | 是 | 调用方幂等 UUIDv4；重发同一操作保持不变 |
| `videoId` | string | 是 | 由模型服務簽發的短期不可猜測來源 ID；需同時驗證 OAuth2 本人身分，不能僅憑 ID 存取。 |
| `prompts` | VideoPrompt[] | 是 | 完整點選快照，frameIndex 嚴格升序且唯一；每幀 1–64 點，至少一個正點。；項數≥1；項數≤64 |

**請求示例**

```json
{
  "requestId": "3f837f9a-de59-460d-a899-f66be787b366",
  "videoId": "uM3Jr3Q_t9VbWm7dYfP94A",
  "prompts": [
    {
      "frameIndex": 0,
      "points": [
        {
          "x": 0.2,
          "y": 0.2,
          "positive": true
        }
      ]
    }
  ]
}
```

**成功 data：Propagation**

| 欄位 | 類型 | 必填 | 約束與說明 |
|---|---|---|---|
| `propagationId` | string (uuid) | 是 | 模型服務產生的不可變傳播結果 ID（UUIDv4）；同一有效重試返回同一 ID，不作身分驗證或 MinIO key。 |
| `frameCount` | integer | 是 | ≥1；≤18000 |
| `validFrameCount` | integer | 是 | ≥0；≤18000 |
| `canGenerate` | boolean | 是 |  |
| `selected` | SelectedVideoFrame[] | 是 | canGenerate=true 恰16組，依 frameIndex、ptsUs 升序；false 恰0組 |
| `reasonCode` | string | 條件／可選 | 最后一项仅在模型团队具有可靠判定能力后启用；INSUFFICIENT_VALID_FRAMES / TRACKING_LOST / INSUFFICIENT_VIEW_COVERAGE |

```json
{
  "code": 0,
  "message": "Success",
  "data": {
    "propagationId": "b765fb98-c929-4a22-8adb-c03ddfb304ad",
    "frameCount": 16,
    "validFrameCount": 16,
    "canGenerate": true,
    "selected": [
      {
        "frameIndex": 0,
        "ptsUs": 0,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC",
        "imageBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAD0lEQVR4nGNgiJoGQhAKABf2A8Hd4bVRAAAAAElFTkSuQmCC",
        "imageContentType": "image/png"
      },
      {
        "frameIndex": 1,
        "ptsUs": 40000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC",
        "imageBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEElEQVR4nGNgjJoGRAwQCgAYFgPFG8F23AAAAABJRU5ErkJggg==",
        "imageContentType": "image/png"
      },
      {
        "frameIndex": 2,
        "ptsUs": 80000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC",
        "imageBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEElEQVR4nGNgipoGRAwQCgAYNgPJxQfZ9wAAAABJRU5ErkJggg==",
        "imageContentType": "image/png"
      },
      {
        "frameIndex": 3,
        "ptsUs": 120000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC",
        "imageBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEElEQVR4nGNgjpoGRAwQCgAYVgPNibvtsQAAAABJRU5ErkJggg==",
        "imageContentType": "image/png"
      },
      {
        "frameIndex": 4,
        "ptsUs": 160000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC",
        "imageBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEElEQVR4nGNgiZoGRAwQCgAYdgPR0W8ekQAAAABJRU5ErkJggg==",
        "imageContentType": "image/png"
      },
      {
        "frameIndex": 5,
        "ptsUs": 200000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC",
        "imageBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEElEQVR4nGNgjZoGRAwQCgAYlgPVfOYxVwAAAABJRU5ErkJggg==",
        "imageContentType": "image/png"
      },
      {
        "frameIndex": 6,
        "ptsUs": 240000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC",
        "imageBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEElEQVR4nGNgi5oGRAwQCgAYtgPZoiCefAAAAABJRU5ErkJggg==",
        "imageContentType": "image/png"
      },
      {
        "frameIndex": 7,
        "ptsUs": 280000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC",
        "imageBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEElEQVR4nGNgj5oGRAwQCgAY1gPd7pyqOgAAAABJRU5ErkJggg==",
        "imageContentType": "image/png"
      },
      {
        "frameIndex": 8,
        "ptsUs": 320000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC",
        "imageBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEElEQVR4nGPgiJoGRAwQCgAY9gPhLUxcxQAAAABJRU5ErkJggg==",
        "imageContentType": "image/png"
      },
      {
        "frameIndex": 9,
        "ptsUs": 360000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC",
        "imageBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEElEQVR4nGPgjJoGRAwQCgAZFgPlOHkUZgAAAABJRU5ErkJggg==",
        "imageContentType": "image/png"
      },
      {
        "frameIndex": 10,
        "ptsUs": 400000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC",
        "imageBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEElEQVR4nGPgipoGRAwQCgAZNgPp5r+7TQAAAABJRU5ErkJggg==",
        "imageContentType": "image/png"
      },
      {
        "frameIndex": 11,
        "ptsUs": 440000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC",
        "imageBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEElEQVR4nGPgjpoGRAwQCgAZVgPtqgOPCwAAAABJRU5ErkJggg==",
        "imageContentType": "image/png"
      },
      {
        "frameIndex": 12,
        "ptsUs": 480000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC",
        "imageBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEElEQVR4nGPgiZoGRAwQCgAZdgPx8td8KwAAAABJRU5ErkJggg==",
        "imageContentType": "image/png"
      },
      {
        "frameIndex": 13,
        "ptsUs": 520000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC",
        "imageBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEElEQVR4nGPgjZoGRAwQCgAZlgP1X15T7QAAAABJRU5ErkJggg==",
        "imageContentType": "image/png"
      },
      {
        "frameIndex": 14,
        "ptsUs": 560000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC",
        "imageBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEElEQVR4nGPgi5oGRAwQCgAZtgP5gZj8xgAAAABJRU5ErkJggg==",
        "imageContentType": "image/png"
      },
      {
        "frameIndex": 15,
        "ptsUs": 600000,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC",
        "imageBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEElEQVR4nGPgj5oGRAwQCgAZ1gP9zSTIgAAAAABJRU5ErkJggg==",
        "imageContentType": "image/png"
      }
    ]
  }
}
```

**失敗示例（HTTP 200）**

```json
{
  "code": 409,
  "message": "Propagation already in progress.",
  "data": null
}
```


### 3.2.5 · POST `/api/image2cad/v1/video/preview` · 播放已發布的 Mask 疊加影片

**通道 A | application/json | OAuth2 Proxy 注入並由模型端驗證 ID token ＋公開 A-only X-API-Key**

按 `videoId`、`propagationId` 精確查詢 owner 綁定且已完整發布的不可變 MP4，任意 Pod 可讀，無推理、不重新編碼。不提供 GET、外部 URL 或 presigned URL。`canGenerate=false` 但傳播成功仍須有可播放預覽，方便確認追蹤失敗。真正推理／編碼／寫入錯誤不能回傳成功結果。成功只回 HTTP 200 `video/mp4` 原始二進位（非 JSON、非 Base64），H.264/yuv420p、原始顯示相對時間軸、≤1280×720（建議 480p 或 720p，保證寬高比）、≤180s、≤32 MiB；顯示透明色 Mask 疊加，追蹤丟失幀無疊加。模型端從私有 MinIO 有界串流，失敗在送出首個位元組前返回 HTTP 200 JSON 業務 envelope；傳輸途中故障必須中止連線，前端不得把不完整 Blob 當作成功。`Cache-Control: private, no-store`、`X-Content-Type-Options: nosniff`。客戶端驗證 MIME、大小及播放器可解碼，再播放 Blob URL；切換素材或提示、離頁時取消舊請求並 revoke URL。正式生成必須經使用者確認同一不可變預覽、`canGenerate=true`、16 組實際原尺寸影格及二值 Mask；不以低解析度影片截圖替代。

**請求欄位**

| 欄位 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `videoId` | string | 是 | 已驗證 owner 的原片來源 ID |
| `propagationId` | string (UUIDv4) | 是 | 已發布傳播結果 ID |

```json
{
  "videoId": "uM3Jr3Q_t9VbWm7dYfP94A",
  "propagationId": "b765fb98-c929-4a22-8adb-c03ddfb304ad"
}
```

**成功（HTTP 200）** `Content-Type: video/mp4`，二進位檔案；沒有 code/message/data。

**失敗（HTTP 200 application/json）** 未知／跨 owner／過期來源統一 410；同 owner 未發布結果 404；無效欄位 422；已發布結果暫時取不到 503。

```json
{
  "code": 410,
  "message": "Video source expired.",
  "data": null
}
```

**互動 BUSY**：未受理且尚未讀寫時回 HTTP 200 `{"code":429,"message":"Image2CAD busy.","data":null}`；依 §1.4.1 最多三次自動退避。身份不合法 HTTP 403。

### 3.2.6 · POST `/api/image2cad/v1/reconstruction/execute` · 快速分发一次生成

**通道 B | application/json | 僅 Workshop Worker 私網呼叫；X-API-Key: <WORKSHOP_INTERNAL_API_KEY>，不轉發瀏覽器 Authorization。**

1. Worker 先在 PG 原子预占名额，分配唯一 dispatchId (UUIDv4)，再发短时请求。requestId 是生成 attempt 的不变 UUID（不是浏览器 job/create 的 requestId）。用户安全重试产生新 attempt、requestId 和输出键；BUSY/未授权重分发只换 dispatchId，不换 attempt/输入输出键。
2. 模型端检查 schema，再以非阻塞原子锁申请本地生成执行槽。没有本地槽且本次未申请 claim、未计算，返回明确 state=busy；不得 accepted 后丢弃。HTTP 429/503、超时/断线或格式错误不等价于 BUSY。
3. 有槽时创建独一 executionId（单个本地任务实例，重启不得重用），POST Workshop callback event=claim。只有收到身份匹配且有效的 granted:true ACK 后才能启动推理。模型登记并持有这个任务实例，再快速返回 accepted；计算后台进行，不维持数分钟 HTTP 连接。accepted 回覆本身不授予执行权：若 PG 没有匹配的 executionId，记录协议异常，保留预占至安全撤销检查。claim/ACK 失联不得猜测授权；存活的同一实例可重送同一 claim。若决定不能运行，确认已授予后报告权威失败且不启动计算。
4. 大文件仍由模型读 MinIO；先核对 input 两个 SHA、掩膜和结构，再推理。影片正式來源是16個實際影格的 source.zip ＋ selection.json；不再下載 MP4，不接受舊 masks selection。请求 ACK 不是最终状态，Callback 甚至可能先于 execute ACK 到达。
5. 回调 Origin 为部署固定配置，不允许请求注入任意 callback URL。V2.4 删除旧 POST reconstruction/receipt。

**请求字段**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| requestId | UUIDv4 | 是 | attempt ID，跨 preaccept 重分发不变 |
| dispatchId | UUIDv4 | 是 | PG 当前分发唯一 ID；只有关闭旧未授予分发才换 |
| sourceType | image / video | 是 | 保留 |
| input | Input | 是 | 保留原件/选择的 bucket、两个完整 key、两个 SHA |
| output | Output | 是 | 模型 key、七个视角 key（新增 iso）、receiptKey；全为平台分配私有键，互不重复 |

**请求示例：**

```json
{
  "requestId": "3f837f9a-de59-460d-a899-f66be787b366",
  "sourceType": "video",
  "input": {
    "bucket": "workshop-private",
    "mediaKey": "robotic_workshop/3d_workbench/T001/2026/12/23/jobs/J001/input/1-4b5bf115-1f2d-48a5-af3e-613bfdc4108a/source.zip",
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
      "bottom": "robotic_workshop/3d_workbench/T001/2026/12/23/assets/A001/previews/bottom.png",
      "iso": "robotic_workshop/3d_workbench/T001/2026/12/23/assets/A001/previews/iso.png"
    },
    "receiptKey": "robotic_workshop/3d_workbench/T001/2026/12/23/jobs/J001/attempts/3f837f9a-de59-460d-a899-f66be787b366/receipt.json"
  },
  "dispatchId": "b721c2f1-c3aa-45ad-9f03-557f76c1f031"
}
```

**成功 data：ExecuteResult**

| 字段 | 类型 | 必填/条件 |
|---|---|---|
| requestId, dispatchId | UUIDv4 | 是，必须与本请求完全匹配 |
| state | accepted / busy | 是；accepted=已取得唯一授权且本地任务已登记；busy=本请求未 claim、未计算、无后续执行 |
| executionId | UUIDv4 | accepted 必填；busy 禁止 |
| retryAfterSeconds | integer 1..60 | busy 必填；accepted 禁止 |

**已受理（HTTP 200）**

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

**确实忙碌（HTTP 200；成功获取分发决定，不是生成成功）**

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

**失败示例（HTTP 200；没有授权，不得开始）**

```json
{
  "code": 409,
  "message": "Dispatch is not granted.",
  "data": null
}
```

code≠0 或 transport 失败不自动释放名额；Worker 对照 PG 当前 dispatchId 是否已有 grant。仅 schema 合法、IDs 匹配的 busy 且 PG 未授予 CAS 成立才释放。若授权已提交，迟到的 busy 或旧 ACK 不可改变状态。

## 4. Workshop Backend：7 个接口（6 公共任务 + 1 内部 Callback）


| 编号 | POST Endpoint | 通道 | 用途 |
|---|---|---|---|
| 4.2.1 | `/api/workbench/v1/job/create` | C | 确认生成，完整输入后才入队 |
| 4.2.2 | `/api/workbench/v1/job/list` | C | 公共任务中心分页筛选与状态统计 |
| 4.2.3 | `/api/workbench/v1/job/detail` | C | 公共任务详情 |
| 4.2.4 | `/api/workbench/v1/job/retry` | C | 原任务安全重试 |
| 4.2.5 | `/api/workbench/v1/job/preview` | C | 读取指定执行版本的单张预览 |
| 4.2.6 | `/api/workbench/v1/job/decide` | C | 保存或废弃指定执行 |
| 4.2.7 | `/api/workbench/v1/internal/job-callback` | D | 内部原子启动授权与执行事件；浏览器不可访问 |


### 4.2.1 · POST `/api/workbench/v1/job/create` · 确认生成，完整输入后才入队

建立前於同一工作區檢查 SINGLE- 模型名稱；已儲存、上傳中、生成中、待驗收名稱不可重複。HTTP 200 code=409 提示更名，無新任務入列；原 requestId 重放仍可取得已提交結果。


瀏覽器 FormData 可將 selection 以 application/json Blob 傳送（Content-Disposition 可帶 filename="blob"）；檔名只作傳輸裝飾、不解析路徑、不當成第二個檔案。也接受既有不帶 filename 的 JSON metadata。其他非 file 欄位不得有 filename；selection 重複、錯誤 JSON、非 application/json 的命名 part、超限均拒絕，metadata 必須在 file 前。



**通道 C | multipart/form-data | 通道 C 要求 Authorization: Bearer token**

同一 requestId＋actor/workspace/规范化元数据及 mediaSha256（多圖片、影片影格使用 ordered views SHA）绑定一个 Job。正式接入 Workbench 每次重新讀取 `workbench_policy` 目前 DB 媒體限額；成功/在途原 requestId 仍依既有冪等語義，不能以舊前端快照或 UI 控制取代後端驗證。先保留 uploading attemptNo=0；按大小、格式、摘要、真实解码及 Mask 校验所有输入，私有 MinIO 暂存完整且读回后才在 PG 同一事务建 attempt=1/queued。上传失败为 upload_failed attemptNo=0；回原页面且仍持有原 File、selection、原 requestId 时完整重传同输入，不用 job/retry。若页面关闭已丢失原数据，不能伪造原 requestId 或重新跑 AI；只能由用户开启新的上传操作。上传中同键请求只返回 uploading 当前状态，不抢占有效 owner；后台使用 upload fence、owner、到期时间和独立暂存键，防止旧请求在超时后提交。


**请求字段**

**ImageGenerateRequest**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `requestId` | string (uuid) | 是 | 调用方幂等 UUIDv4；重发同一操作保持不变 |
| `name` | string | 是 | 模型名称后缀，去除首尾空白；不要带系统前缀；显示名允许常见标点，禁止控制字元，匯出另安全處理；长度≥1；长度≤128 |
| `sourceType` | image | 是 | 见业务规则 |
| `mediaSha256` | string | 是 | 实际内容 SHA-256 小写十六进制 |
| `selection` | ImageSelection | 是 | 见业务规则 |
| `file` | binary | 是 | 文件分段；示例 @xx 是文档表示，不是实际字符串 |
**MultiImageGenerateRequest（同一物體，多圖片）**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `requestId` | string (uuid) | 是 | 與單圖相同冪等語義 |
| `name` | string | 是 | 同 ImageGenerateRequest |
| `sourceType` | image | 是 | 不新增 sourceType 或子任務 |
| `selection` | MultiImageSelection | 是 | `views` 有序，2–16 個，每項對應一個 file |
| `file` | binary[] | 是 | 有序重複同名 multipart file 分段，不是 JSON 或 ZIP |

頂層禁止 `mediaSha256`；每張 SHA 在 views 元素中。僅單圖必須頂層 scalar SHA；單圖與多圖共用 DB 動態業務上限，Provider/後端絕對硬上限20 MB／張及影片200 MB／180s，單 mask 解碼後≤2MiB。多圖為標準能力，單圖 wire 不變；影片按下方新契約。

**VideoGenerateRequest**

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `requestId` | string (uuid) | 是 | 调用方幂等 UUIDv4；重发同一操作保持不变 |
| `name` | string | 是 | 模型名称后缀，去除首尾空白；不要带系统前缀；显示名允许常见标点，禁止控制字元，匯出另安全處理；长度≥1；长度≤128 |
| `sourceType` | video | 是 | 保留來源型別，不依賴多圖 flag |
| `selection` | VideoSelection | 是 | 16 個有序 views，metadata 必須在 file 前 |
| `file` | binary[] | 是 | 恰16個重複同名 multipart parts，每個為實際來源影格 JPEG/PNG（非 MP4／ZIP） |

禁止頂層 mediaSha256；每個 view 含其實際檔案 SHA。每張≤2MiB、圖片合計≤32MiB，對應 mask 各≤2MiB。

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

**多圖片提交示例（JSON 表示 multipart 概念）**

```json
{
  "requestId": "3f837f9a-de59-460d-a899-f66be787b366",
  "name": "LoadPort Multi",
  "sourceType": "image",
  "selection": {
    "views": [
      {
        "mediaSha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "width": 2,
        "height": 2,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "mediaSha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        "width": 2,
        "height": 2,
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      }
    ]
  },
  "file": [
    "@front.png",
    "@side.jpg"
  ]
}
```

```bash
curl -X POST "$ORIGIN/api/workbench/v1/job/create" \
  -H "Authorization: Bearer $TOKEN" \
  -F requestId=3f837f9a-de59-460d-a899-f66be787b366 -F "name=LoadPort Multi" -F sourceType=image \
  -F 'selection=<multi-selection.json;type=application/json' -F file=@front.png -F file=@side.jpg
```

**视频提交完整例（16 帧）**

```json
{
  "requestId": "e1d63076-5221-435e-8d44-883340712345",
  "name": "Wafer Gripper",
  "sourceType": "video",
  "selection": {
    "propagationId": "b765fb98-c929-4a22-8adb-c03ddfb304ad",
    "width": 2,
    "height": 2,
    "frameCount": 16,
    "views": [
      {
        "frameIndex": 0,
        "ptsUs": 0,
        "mediaSha256": "349f81b488664b63620d3c26071741a9669921ce609e666ea5bb3037f7a4da26",
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 1,
        "ptsUs": 40000,
        "mediaSha256": "2483c59f82e1121eeb4622ea6edf9ca207d69ea3f2fc85f093814b9197aa50c1",
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 2,
        "ptsUs": 80000,
        "mediaSha256": "610401280d629285d7d9b4e502ef4fb8d0de5bcc99dcf86d564c5da570ea32cc",
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 3,
        "ptsUs": 120000,
        "mediaSha256": "f9970512a5d3c14bb6753fc9946e4ace6f6cb3ba01c8380beed8b4f0dd21d770",
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 4,
        "ptsUs": 160000,
        "mediaSha256": "4ea298d592400e85fdb6a9e3bca3948bd0c826c6255a1ec51abdbbffe265c86d",
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 5,
        "ptsUs": 200000,
        "mediaSha256": "0ed30093aa97a2c4249156a2b25115b847554f4010a621ca7a451adcd59d9c16",
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 6,
        "ptsUs": 240000,
        "mediaSha256": "cfc5ebcaf7e8165539d418f2e51dbdbd2e65396d9ef2012b1d60ac89555a47a0",
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 7,
        "ptsUs": 280000,
        "mediaSha256": "76b914eaeb0060ca669bd5e2bf93706060b35d4f9b196a39903e83d3aea16255",
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 8,
        "ptsUs": 320000,
        "mediaSha256": "d5057bd4d342b200da2c32ff36baa213bca5f4f377fbf5d54c56b894b889585a",
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 9,
        "ptsUs": 360000,
        "mediaSha256": "3fcba026f6aeca8569030cc5fa71e51c71e7948fa09db76908ddd43905e194d2",
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 10,
        "ptsUs": 400000,
        "mediaSha256": "765b702929719ff0b5c71323aec7630c9bfa0d79fded44fb346ad788cf0e2dbf",
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 11,
        "ptsUs": 440000,
        "mediaSha256": "378e0221f09b6b7e9cd7308c001f05e864bf28465cf13349bba8b2c8fc2430c1",
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 12,
        "ptsUs": 480000,
        "mediaSha256": "8c99fd3fda2ede93534500d9aa04de0b39456f22009ef18bbde48ddc5fa1fa84",
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 13,
        "ptsUs": 520000,
        "mediaSha256": "9fb722a5ee56df02e6d5e045de9d0021d545e350b13480b4f21cea59d8ff4c87",
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 14,
        "ptsUs": 560000,
        "mediaSha256": "bf384342ff9b3b2a652b2b5acdc464e78adc1eecd3fb07d9ff1cc53dc7b1a4f3",
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      },
      {
        "frameIndex": 15,
        "ptsUs": 600000,
        "mediaSha256": "851c27ed549173b4eb038ee320b2735f768e8f9f37939eae8a679ccd28237184",
        "maskBase64": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADElEQVR4nGP4zwAEAAUBAQC7GRCuAAAAAElFTkSuQmCC"
      }
    ]
  },
  "file": [
    "@frame-00.png",
    "@frame-01.png",
    "@frame-02.png",
    "@frame-03.png",
    "@frame-04.png",
    "@frame-05.png",
    "@frame-06.png",
    "@frame-07.png",
    "@frame-08.png",
    "@frame-09.png",
    "@frame-10.png",
    "@frame-11.png",
    "@frame-12.png",
    "@frame-13.png",
    "@frame-14.png",
    "@frame-15.png"
  ]
}
```

```bash
curl -X POST "$ORIGIN/api/workbench/v1/job/create" \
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
        "canRetry": false,
        "availableViews": []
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
| `availableViews` | View[] | 是 | 当前授权且已验证的可读视角；非 pending_review/saved 一律为空；saved 后资产软删除也为空；可读历史资产固定六项，新 V2.4 image/video 固定七项（front/back/left/right/top/bottom/iso），不能返回部分视角。JobSummary 与 JobDetail 均必填，列表仅使用 PG 中已核验的 manifest，不对每行访问 MinIO |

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
    "availableViews": [],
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

仅当前 attempt、已验完整的 pending_review/saved、未软删除资产，由同队或授权管理员读取；读取开始时固定当前 PG manifest＋资产 revision 与 attempt，私有桶读取完成后，再次核对授权、同 revision/manifest、状态和未软删除，任一变化拒绝（HTTP 200 code=409 或不可见 404），前端刷新并重新请求。不得从旧 manifest 返回已替换字节。新 V2.4 image/video attempt 必须七视角齐全；V2.3 历史仅六视角的资产不伪造 iso，读取不存在的 iso 返回 code404 / Preview view not available.。读取授权线性化点为最终核验；不能承诺撤销已发出的 bytes。成功 HTTP200 image/png，不暴露 model key；失败 HTTP200 JSON 业务错误。浏览器 POST Blob，Content-Type 分流，及时 revoke。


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


### 4.2.7 · POST `/api/workbench/v1/internal/job-callback` · 内部启动授权及执行结果回调

**通道 D | application/json | 私網 X-API-Key: <WORKSHOP_INTERNAL_API_KEY> ＋ X-Provider-Source: image_video，不接收瀏覽器 Bearer；JSON ≤64 KiB。** 平台按 requestId 查原 attempt 和真实队伍，不接受调用者自报 teamId。该端点在未满足可信网络隔离时禁止生产开放。

| 字段 | 类型 | 必填/条件 | 说明 |
|---|---|---|---|
| requestId | UUIDv4 | 是 | 已有执行 attempt ID |
| dispatchId | UUIDv4 | 是 | 当前分发 ID，旧分发不可 claim |
| executionId | UUIDv4 | 是 | 模型端单个本地任务实例 ID，仅获得授权的实例可执行及回调 |
| event | claim / running / delivering / succeeded / failed | 是 | claim 必须在计算前，其余限已授权实例 |
| requestSha256 | 64位小写 SHA256 | claim 必填，其他禁止 | 模型从 execute 的 requestId、sourceType、input、output 四字段按 UTF8、递归 key 字典序、无额外空白计算；键/路径均 ASCII，无浮点字段。Workshop 使用原有 execute_fingerprint 核对，防止同 ID 不同输入输出；不属于授权 Token |
| progress | number 0..1 | running 可选 | 真实进度单次快照；未知省略；每执行仅允许一次可选 running 事件，不提供流式进度更新 |
| files | Artifact[] | succeeded 必填 | 精确 8 个：1 GLB＋7 PNG；键集合与平台预分配完全相等 |
| errorCode / errorMessage | string | failed 必填 | 稳定机器码＋简洁英文；已确认计算停止、资源释放和不会继续写入 |

三个 ID 加 event 类型已经足够标识幂等事件，不额外添加 eventId 或 dispatchSeq。下表的 R、D、E 为示意；它们不映射 Pod IP。执行者 UUID 由模型端临时创建，不需要模型 PG。若有运维需要，可记录 Kubernetes Pod 名称/UID 作为诊断信息，但不成为防重授权依据。每种权威事件最多一次，终态 succeeded/failed 二选一；重复发送必须具有完全相同的规范字段，回调去重使用 PG 存储的各事件摘要（字段校验后规范化）。禁止多余字段、空值、错误类型；未授权者、旧 dispatchId、跨 attempt、输入摘要不符及矛盾状态均拒绝。

| 阶段 | requestId（job_execute_log.id） | 当前 dispatchId | executionId | 结论 |
|---|---|---|---|---|
| 初次分发到 A | R1 | D1 | NULL | 预占名额，尚未授权 |
| A 明确 BUSY 或原子证实未授权后撤销 | R1 | D2（下次领取时） | NULL | D1 失效，不创建第二行 execution log |
| B claim 成功 | R1 | D2 | E1 | 唯一获得开始权 |
| B terminal callback | R1 | D2 | E1 | 核对三者，终态一次性释放 |

如果 D1 已 claim 则不能换 D2，必须等原 D1 的权威终态；如果 D1 从未 claim，则先在 PG 原子撤销再发 D2，迟到 D1 无权开始计算。不存在合规旧 D1 计算完成但平台同时派发 D2 的情形。仅用 requestId 无法在超时后安全区分撤销 epoch；只允许断线后人工对账的设计才可省去这两项识别。

#### A. claim：实际计算前的原子启动门闩

**请求**

```json
{
  "requestId": "3f837f9a-de59-460d-a899-f66be787b366",
  "dispatchId": "b721c2f1-c3aa-45ad-9f03-557f76c1f031",
  "executionId": "4da7f7fa-a8aa-4efc-9bd5-491b4e96cd30",
  "event": "claim",
  "requestSha256": "8fc75c1df2e6c2313b9de6d3422dcb7cd582b92b0242933b217fd3bc7b9cc3e5"
}
```

Workshop PG 锁当前 attempt 及配额配置，先核对 attempt、dispatchId、不可变摘要及未释放状态。若已持久授权给同一仍存活 executionId 且 claim 内容完全相同，幂等返回原 grant ACK（即使原 dispatch_deadline 已过，仍须在固定生成截止及宽限内），这不是新授权。若尚无授权者，必须有已提交 sent_at 且数据库时钟未超过 dispatch_deadline，才原子保存 executionId/claim 摘要/claimed_at。不同执行实例、不同内容、旧 epoch、已撤销、delivering（已释放）或终态全部 409，不可计算。授权 ACK 在 PG commit 后发送。授权和撤销共用锁顺序，二者不会同时成功。

**成功（HTTP 200）：**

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

**拒绝（HTTP 200）：**

```json
{
  "code": 409,
  "message": "Dispatch is no longer eligible for execution.",
  "data": null
}
```

claim ACK 若丢失，只有原存活实例重送同一请求；本地必须确保重放 ACK 不再次启动。进程销毁／重启后禁止复用旧 executionId。若已授权但无法启动，且能确认完全未开始／无后续写入，发送权威 failed；沒有確證不得提前釋放；平台固定截止撤銷的是邏輯授權。

#### B. 生成状态及终态

| Event | 模型端触发条件 | Workshop PG 处理 |
|---|---|---|
| running | 原授权实例实际开始；可省略 | 更新权威状态，不重复占用 |
| delivering | 所有需要 GPU／计算名额的阶段结束，本地锁实际释放；若生成视图仍需 GPU 不提前发送，可省略 | 释放逻辑名额一次；仍等待交付，前端保持 running |
| succeeded | GLB+7 PNG 全齐、验证 manifest、条件写终态 receipt.json 后，无后续写入 | 持久终态、释放未释放名额；独立任务读回核验八个对象后才进入 pending_review |
| failed | 已停止计算及写入、释放实际资源，并持久失败回执（MinIO 自身不可用见2.4） | 持久终态、英文错误、释放一次；条件满足才允许用户主动重试 |

**计算结束／开始交付：**

```json
{
  "requestId": "3f837f9a-de59-460d-a899-f66be787b366",
  "dispatchId": "b721c2f1-c3aa-45ad-9f03-557f76c1f031",
  "executionId": "4da7f7fa-a8aa-4efc-9bd5-491b4e96cd30",
  "event": "delivering"
}
```

**成功终态：** 下例所有大小及 SHA 合成，仅用于结构验证；私有 receipt.json 即同一终态请求体，不包 envelope、不列入 files。

```json
{
  "requestId": "3f837f9a-de59-460d-a899-f66be787b366",
  "dispatchId": "b721c2f1-c3aa-45ad-9f03-557f76c1f031",
  "executionId": "4da7f7fa-a8aa-4efc-9bd5-491b4e96cd30",
  "event": "succeeded",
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

**确认失败：**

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

**成功事件 ACK：** PG 事件已提交，不代表模型输出已由平台核验。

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


非 claim 的成功 data 统一为 requestId/dispatchId/executionId/event/applied/state（state=accepted/running/delivering/succeeded/failed）。首次推进 applied=true 且 state 与 event 相同；applied=false 仅允许同授权实例迟到的 running/delivering。每次执行至多一个 running 快照，完全相同内容重放；files 按 key 规范排序后计算摘要，重复 key 即便不同 SHA 也不合法。同授权实例的有效迟到 running/delivering 可 applied=false，不能倒退；精确重复返回原持久化 ACK。同事件但内容不同，互斥终态矛盾，旧 attempt 或不同 executionId 返回 409 并告警。claim 例外：关闭／终态不可重放成可启动授权。

传输失败、HTTP 429/5xx 或业务503/429 按 5/10/20/40/60 秒＋jitter 重送相同内容；告警后仍有界退避。终态回执已经持久后可停止直接回调重试，由平台异常对账读取；若回执未能持久化，原存活实例必须持续重试终态事件并告警（不得因时间到期丢弃唯一停止证据）。409 stale/互斥冲突停止并告警，403 未授权停止并告警，422 格式错误仅修正可安全修正的原操作且绝不新建 executionId；若物理计算/写入确定停止、没有已提交终态或矛盾 receipt，可改发真实 failed/DELIVERY_INVALID，否则进入人工对账；其他永久错误人工核对。若 callback ACK 丢失，原事件安全重送。Workshop 只在 callback 请求事务处理状态及权利，不在事务中下载 GLB/PNG；提交成功后有界核验任务完成文件校验。异常回执走同一内部状态转移函数，不绕过授权。

## 5. 嵌套数据结构及验证边界

字段表中 `条件/可选` 必须结合接口条件及 OpenAPI JSON Schema；例如 canGenerate=true 必須返回 16 幀，生成成功必须八件，失败任务须 errorCode，列表可重试信息由后端判断。下面列出公共嵌套类型。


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

### SelectedVideoFrame（僅 propagate 回應）

| 欄位 | 類型 | 必填 | 約束與說明 |
|---|---|---|---|
| `frameIndex,ptsUs,maskBase64` | FrameMask | 是 | 原始顯示幀與相對首個 PTS；二值非空對應 mask |
| `imageBase64` | string | 是 | 實際解碼來源幀校正方向與原尺寸；標準 Base64，非 data URI，解碼 ≤2MiB；長度≤2796204 |
| `imageContentType` | image/jpeg / image/png | 是 | 應與真實圖像位元組一致；不可包含預覽疊加 |

### ImageSelection

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `width` | integer | 是 | 校正方向后的原尺寸，px；总像素不超过 16,777,216；≥1；≤8192 |
| `height` | integer | 是 | 校正方向后的原尺寸，px；总像素不超过 16,777,216；≥1；≤8192 |
| `maskBase64` | string | 是 | 标准 Base64 灰度 PNG，无 data URI；解码不超过 2 MiB；长度≥12；长度≤2796204 |

### MultiImageSelection

| 欄位 | 類型 | 必填 | 約束與說明 |
|---|---|---|---|
| `views` | MultiImageView[] | 是 | 2–16 張有效同一目標的分割結果；與同名 file parts 順序一致；不同內容 SHA |
| `views[].mediaSha256` | string | 是 | 該圖片實際 bytes SHA-256（64 位小寫十六進制） |
| `views[].width,height,maskBase64` | ImageSelection | 是 | 該張圖片校正尺寸與完整原尺寸二值 mask |

服務端持久格式每個 view 唯一新增 `fileName`（ZIP 內實際 `000.jpg`/`001.png` 等）；不可由 Web 傳入。

### VideoSelection

| 欄位 | 類型 | 必填 | 約束與說明 |
|---|---|---|---|
| `propagationId` | string (uuid) | 是 | 模型服務產生的不可變傳播結果 ID（UUIDv4）；同一有效重試返回同一 ID，不作身分驗證或 MinIO key。 |
| `width` | integer | 是 | 校正方向后的原尺寸，px；总像素不超过 16,777,216；≥1；≤8192 |
| `height` | integer | 是 | 校正方向后的原尺寸，px；总像素不超过 16,777,216；≥1；≤8192 |
| `frameCount` | integer | 是 | ≥16；≤18000 |
| `views` | VideoFrameView[] | 是 | 恰16組，與重複 file parts 順序一致 |
| `views[].frameIndex,ptsUs,maskBase64` | FrameMask | 是 | 幀序、PTS 皆嚴格升序，mask 與實際影格尺寸一致 |
| `views[].mediaSha256` | string | 是 | 該 JPEG/PNG 實際 bytes SHA-256，64 位小寫十六進制 |

服務端持久格式每個 view 唯一新增 fileName（ZIP 內實際 `000.jpg`／`001.png` 等），不能由 Web 輸入；無頂層 mediaSha256。

### Input

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `bucket` | string | 是 | 部署配置的私有 bucket；长度≥3；长度≤63 |
| `mediaKey` | string | 是 | 平台指定完整私有 S3 对象键，不是 URL；單圖原件或多圖／影片 16 幀 source.zip；长度≥1；长度≤1024 |
| `selectionKey` | string | 是 | 平台指定完整私有 S3 对象键，不是 URL；长度≥1；长度≤1024 |
| `mediaSha256` | string | 是 | 实际内容 SHA-256 小写十六进制 |
| `selectionSha256` | string | 是 | 实际内容 SHA-256 小写十六进制 |

### Output

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `bucket` | string | 是 | 部署配置的私有 bucket；长度≥3；长度≤63 |
| `modelKey` | string | 是 | 平台指定完整私有 S3 对象键，不是 URL；长度≥1；长度≤1024 |
| `views` | OutputViews | 是 | 七个指定视角键，见业务规则 |
| `receiptKey` | string | 是 | 独立私有终态回执完整对象键，非 URL，长度 1..1024，不与八个结果键相同 |

### OutputViews

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `front` | string | 是 | 平台指定完整私有 S3 对象键，不是 URL；长度≥1；长度≤1024 |
| `back` | string | 是 | 平台指定完整私有 S3 对象键，不是 URL；长度≥1；长度≤1024 |
| `left` | string | 是 | 平台指定完整私有 S3 对象键，不是 URL；长度≥1；长度≤1024 |
| `right` | string | 是 | 平台指定完整私有 S3 对象键，不是 URL；长度≥1；长度≤1024 |
| `top` | string | 是 | 平台指定完整私有 S3 对象键，不是 URL；长度≥1；长度≤1024 |
| `bottom` | string | 是 | 平台指定完整私有 S3 对象键，不是 URL；长度≥1；长度≤1024 |
| `iso` | string | 是 | 平台指定的等角视角 PNG 完整对象键，非 URL；长度1..1024 |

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

### 6.1 部署与并发配置（不固定 Pod 数量）

```mermaid
flowchart LR
    B[Browser] --> API[Workshop API replicas N]
    API --> PG[(PG job/attempt/runtime_config)]
    W[Image Worker replicas W] --> PG
    T[Text Worker replicas T] --> PG
    W -->|short execute POST| S[K8s Image2CAD Service]
    S --> P1[AI Pod 1: generation slot 1]
    S --> P2[AI Pod 2: generation slot 1]
    S --> PN[AI Pod N: generation slot 1]
    P1 & P2 & PN -->|private callback| API
    P1 & P2 & PN --> M[(MinIO: inputs, 8 outputs, receipt)]
    API --> M
```

K8s Service 处理网络分流，不保证了解 GPU 忙碌或严格均匀；Worker 不维护 Pod IP、不与模型副本一对一绑定。以 Deployment/Helm 环境值配置副本数、每 Pod 生成执行限制（本次模型团队约定1，不等于 HTTP 并发1）、HTTP worker process 数，禁止把示例4写死。Workshop 控制逻辑名额，模型 Pod 控制实际资源负载；分割、健康检查、其他非生成接口独立并发／资源限制。视频来源还需§1.7.1–1.7.3 的跨 Pod 共用 MinIO 驗收，禁止 sticky routing。

| runtime 配置 | 范围／语义 | 推荐初始值（仅示例，非固定） |
|---|---|---|
| maxActive | global、image_video、text 独立上限 | global=4、两类各2可沿用V2.3；若 AI 有4个可用生成 Pod 且专供 image，则可调 image=4；以实际容量为准 |
| workerMaxActive | Image/Video 每 Worker 进程当前保留的名额上限，不适用于 Text | 1或2，按部署 配置；不是每个 Pod 内含多少 Python thread |
| busyBaseSeconds / busyMaxSeconds / busyAlertSeconds / busyCooldownSeconds | job_runtime_config：來源退避与 global 异常告警及冷却 | 30 / 90 / 300 / 60；預設三次退避 30/60/90 秒，无 jitter；max(服务 retryAfterSeconds，min(base×次数, max))，服务较长值优先 |
| executeDeadlineSeconds / dispatchGrantWindowSeconds | 单次HTTP执行请求整体时限／PG分发授权窗口 | 40s / 45s，connect5s，claim私网调用短时限；不是生成时限 |
| AP generation timeout / reconcile grace | 已授权但无进展的异常补偿 | Image 600s、Text 1800s；最終60s 寬限；截止後平台撤銷邏輯授權 |
| leaseSeconds / heartbeatSeconds | Worker DB 处理租约，用于故障接管和核验 | 240s / 30s 沿用V2.3；不当成模型任务生命周期 |

全域 cap 可取两类合计预算，也可更小；可设0 暂停新分发。运行中将 cap 降至当前占用以下时仅禁止新增、等待自然排空，不强制结束正在生成的任务。假设4个 Workshop Pod、4个 Image Pod、global4、image4、每 Worker1，四个并发领取事务最多各授权1，合计4。8个 Workshop Pod 或2个 AI Pod 情况均不凭 Pod 数推导新额度；若模型资源忙，按 BUSY 退避，并调配实际部署/运行配置。Text 使用同一 global 名额及自己的类别资源；当前两类均采用 callback_v24。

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

### 6.3 Workshop Worker / Backend 异常处理

| 情景 | 正确行为 |
|---|---|
| PG 没名额 | 不调 execute；現行無任務時每60秒輪詢，释放后主动竞争 |
| 模型明确 busy | 未耗盡重試額度時原子回 queued、释放临时名额、同 requestId + 新 dispatchId 在到期后领；不增加正式 attemptNo |
| 持续 BUSY | per-job 線性退避，預設30／60／90秒（無 jitter），尊重較長的 provider retryAfterSeconds；超过5分钟告警，类别持续观测到 BUSY 且同一观察窗口无成功授权时可原子设置短 cooldown（busyCooldownSeconds 初始60秒），不能仅因一个任务碰巧连续 BUSY 推定所有 Pod 都忙；用 PG 存储的近期 claimed_at 和 BUSY 观测判断，成功授权复位冷却；同 attempt 達重試上限後失敗、釋放暫佔名額，使用者可手動重試 |
| execute ACK 丢失，未授权 | 先读 PG claim，授予窗口到期且同锁下证明无 grant→独立于旧 Worker lease 原子撤销旧 epoch 并使 fence 失效、释放和重排；晚到旧 claim 拒绝 |
| execute ACK 丢失，已授权 | 真实执行可能已经开始，固定截止前保留名额，严禁重派 |
| Callback ACK 丢失 | 模型重送同 event，PG 幂等 ACK；不重复生成/释放/创建资产 |
| 已授权长时间无回调 | 仅异常 reconciliation 才按 PG 记录的 receipt_key GET 单个私有 JSON（不列 bucket，不扫全部正常运行任务）。Image 600s／Text 1800s 或更早交付期限首次檢查，60s 寬限後最後檢查；有效終態照常，否則平台逾時 failed/release |
| Pod/Worker 重启或只读网络 | Worker lease 可接管 dispatch/verify/reconcile；**不能**以 Ready=false、租约超时或进程重启单独证明 GPU 停止。截止前若運維要提前回收，已授权无回执由同事核对确已终止、不再写（实际执行实例/Pod UID、进程及推理资源证据），再由受限运维 CLI/runbook 调用同一状态转移函数，记录操作者、证据ID、attempt/execution、人工来源和结果至现有 callback_state／受限结构化审计日志；人工核对先读取精确 receipt_key，有效终态优先，事务内重新核对并保证重复操作无效，拒绝矛盾迟到回调；须独立证明原计算进程及最终写入均不再继续，禁止随意 SQL 置 failed 或释放 |
| MinIO 暂不可用 | 不返回假成功，不展示半套文件。已实际释放可报告 delivering；如确定终止交付，权威 failed，恢复安全后清理 |
| PG 不可用 | 不受理/不发 grant/不重复执行；模型本地已授权任务可完成，重送 callback/终态 marker。PG 恢复后再对账 |
| 限额热调 | 原子检查 global/source/Worker，在途 drain，不跨 scope 超发 |

### 6.4 Image2CAD 同事实现清单

- K8s Deployment replicas 由环境决定，不依赖固定4或 Worker 数；通过内部 Service 接收，普通负载均衡不是 GPU idle scheduler。每 Pod 一个生成执行器，本地**原子非阻塞** slot=1；Uvicorn 显式 workers=1（若多 API 进程，单推理执行器＋共享本地门闩，不允许各进程各1），不要用 readiness flapping 作为主要忙碌控制。
- 生成和分割接口采用不同并发限制；生成 backend 不阻塞 event loop，健康/查询/分割仍可服务，前提是推理执行隔离。若共用 GPU/VRAM，实际并发与模型 thread safety 必须实测；资源不足限制分割或分离资源，不保证无条件 GPU 并行。部署 worker 进程与独立模型 executor 是不同概念。
- execute 校验 JSON 和实际允许的 key、占用本地槽，算 requestSha256、创建本地 executionId 调 claim；只有实际 grant ACK 后注册任务并启动一次 GPU compute。已 BUSY 或 claim 拒绝，不计算、释放本地槽。收到授权后短 ACK 返回 accepted；启动失败确认从未执行则权威失败回调。
- 一次执行所有对象按给定完整路径保存，不读取/写入任意其他 key。推理结束且 GPU/所有占用生成配额的计算资源实际停止后才释放本地 slot；如能分离上传阶段可发送 delivering，并对上传 I/O 的并发、临时空间单独有界管理。按既有相机坐标生成七张真实图，不假异构角度；包括 iso 正交相机沿 (+X,+Y,+Z)，投影中心与六视角一致。验证输出成功后持久终态 receipt 再 callback；回调重送固定身份与事件，不伪造失败；本地任务/Model 在正常路径不需要共享 PG 或队列。重启后禁止恢复旧 executionId 的计算任务；如有已完成回执，可以补发终态，但不能重新计算。
- 固定私网 Worker→模型 与 模型→Workshop 路由，仅部署配置；MinIO 权限最小化，不记录 token/密钥/原始文件或 masks。优雅下线停止接收新生成并关闭就绪，但保持 callback 私网连通至 drain 结束；terminationGracePeriodSeconds 依据真实最差生成＋交付时间设置，强制终止后不虚报失败/释放；异常终止要能提供执行实例与资源已释放的实际证据。禁止在无有效授权下启动或用超时后新身份复跑。
- 视频互動按 §1.7.1–1.7.3 共用 MinIO 不可變發布驗收；禁止 sticky routing 或 Pod-local authority，不新增 provider PG。

### 6.5 生产可观测性与发布验收

| 指标 | 关注点 |
|---|---|
| PG 并发名额 | global/source 活跃 unreleased，拆分预占未授权、已授权计算、unknown；已释放的 delivering/verifying 单列 |
| 排队与分发 | 队列深度、最老等待、admission/rate block、BUSY 比率及 cooldown、claim/revoke 次数 |
| Callback 与异常对账 | ACK 延迟和错误、精确重放/冲突、最老 unknown、receipt 缺失/损坏/权限错误 |
| 交付 | verify backlog/时延、对象读回/hash/解码失败、API I/O P95、临时空间/上传体积 |
| 资源与数据库 | PG 锁/连接池等待、CPU/memory、真实模型 Pod 生成 slot/GPU/VRAM，与实际 replica 数对照 |

仅 source/phase/outcome 等低基数指标标签，attempt/dispatch/execution ID 仅在受限结构化日志。unknown 超過 source generation deadline、持续 BUSY 超过 busyAlert（初始5min）、最終 receipt 缺失或錯誤觸發平台逾時、邏輯釋放與告警；不符合当时配置上限的新 admission/grant 为配额不变量破坏，立即告警、暂停新分发；管理员降低上限后既有在途数暂时高于新限额属于合法 drain，不误报为超发。上线前验证真实内网身份隔离、PG 故障、被杀 Pod/Worker 的 grant/compute/delivery/verify、事务已提交 ACK 丢失、跨协议混合窗口、运维重复对账及有效 receipt 竞态。模型服务和部署环境未通过以上门槛则不启用 callback。

### 6.6 与旧代码的变更对照（已实施；历史迁移指引）

| 现有位置（API main f6fc63e） | V2.4 工作 |
|---|---|
| migrations/versions/0002_workshop_v23.py、v23 PG schemas | 新 Alembic revision（不改历史）；扩字段/约束/索引，旧 attempt 保持兼容，不新增第十张表 |
| src/workshop_api/receipt_worker.py 中 GenerationV23Worker.claim / tick / observe | 领取事务与配额保留，分发记录/窗口持久化；replace provider receipt polling with Callback & overdue reconciliation；实现明确 BUSY CAS、未知撤销／保留、verify 分离，逻辑名额不按 HTTP 活跃数 |
| generation_service.py: enqueue_attempt、_VIEW | 保留 Job 与 attempt 创建，分配 iso 和私有 receiptKey；保留 UI phase，新增详情 availableViews |
| generation_routes.py / 私有 router | 新增 D callback 单入口；不复用浏览器身份 scope 依赖，採用私網 X-API-Key + X-Provider-Source；job/preview 接受 iso、核对当前 manifest；job/detail 列实际可预览视图 |
| platform/metadata.py RuntimeChanges runtime/query、runtime/update | 配置/边界/事务锁顺序扩充，window timestamp 持久与安全热调 |
| verify_manifest、finish、cleanup_input / failed delivery GC | 从七个对象扩为八个，历史六图保留、单独 receipt 保留期/清理，不回收活动或引用。检查原 SHA/格式、iso 方向及实际可见性 |
| Frontend | 公共 6 个任务路径、Axios 规则、phase 轮询不变；详情 availableViews/iso，统一预览组件支持6或7张，生成→保存/废弃流程不变；我的模型与 Robot Library 逐步提供 iso，旧图不伪造 |
| Render | AI Provider 生成不调用 Render；Workbench Verify 做有界檔案結構／完整性檢查；原始幾何由私有 Render 編輯入口真正解析，未新增原生 Verify 依賴或重畫七圖；现有用户预览与上传/保存新增私有 `POST /api/render/v1/preview-views`：复用 preview-six 的 multipart 场景请求、响应结构、8 MiB JSON 响应总限额（每张 PNG 存储仍≤8 MiB）、預設512×360 与输入完整性校验；外部 Provider 靜態七視角不要求同此輸出尺寸，只在视图 map 增加 iso（总七图）；preview-six 六图原样兼容。新七图 iso 为严格正交 +X/+Y/+Z 相机，editor frame 既有 iso 轨道 preset 不改。新导入、Robot Library、组装及保存预览用 seven；旧六视图 manifest 继续可读，不伪造 iso。此 Render 私有 API 不计入 Image2CAD 本13接口。 |

V2.4 保持 V2.3 ARM/7z/GLB 降面/完整性重试等已通过的功能；不更改其他编辑服务或独立实验分支。既有 Text2CAD 暂按其已协商 adapter 移交，未来如采用相同 callback 另明确 provider 输入／URDF输出及接入；不可假定本 Image2CAD GLB schema 等同 Text2CAD。

## 7. 迁移与联合验收（V2.4 冻结前）

### 7.1 版本切换和历史资料

- 既有 migration、receipt 相容及历史资产必须保留。旧设计由 Git 历史提供。先协调模型与 Workshop 同时部署 V2.4 支持。Workshop 新增显式部署模式 `IMAGE_CAD_PROTOCOL=callback_v24`；未完成同事上游联调的现有部署默认 `receipt_v23`，旧 receipt adapter 仅用于旧协议，V2.4 内部路径仍按本文。共享 `job_runtime_config` image_video 行新增 provider_protocol，默认 receipt_v23；先通过共享 PG admission_open=false 原子关闭该来源新建/重试入口（已有上传仍可收尾；新建/重试检查与 INSERT/ON CONFLICT 或重新认领写入使用同一配置锁；允许已持久成功的完全相同请求重放，但拒绝新的上传 owner、过期 owner 重新认领或失败新 attempt；既有合法 owner 可完成入队），保持旧协议正数 maxActive 以排空已有 uploading、queued、in-flight、verify；若已暂停仍有队列则恢复旧协议排空，不改写现有分配。同锁事务确认所有非终态任务、活跃 attempt、上传 owner 与待核验任务均清零后设 maxActive=0、停止旧实例，再经既有 runtime/update 审核原子切换 provider_protocol；就绪检查确认部署 env 与 PG 相符并等待限流窗口屏障，最后恢复容量与 admission_open=true。不同模式不能在同一 source 领任务。旧 receipt 不存在时不得继续使用旧 Worker。
- Alembic 新 migration 先扩 fields/nullable/backfill 及约束、索引；旧终态仅从实际记录迁移，不伪造 dispatch_id/execution_id/receipt。PG migration downgrade/cutback 若仍有 callback 状态或需保留的限流历史必须拒绝破坏性回滚，保留扩展列；协议回退执行同一排空及窗口屏障。由于旧逻辑 admission 历史不能代表新 BUSY 重排窗口，协议切换初始按 global、source 各 rate 窗口等待旧记录排空或从可验证的持久历史重建；未证明无旧分发时保守不新增 admission。保留旧就绪资产六视角与原键。新 V2.4 Image/Video attempt 分配七视角＋回执，旧 V2.3已成功只有六图则合法显示六图；必要时通过受保护 Render 明确生成 iso 并核验/更新 manifest，不能填假图。
- 旧 Text adapter、官方 SSO/roster、PG/MinIO TLS/IAM、K8s Gateway/NetworkPolicy 和实际模型服务由真实非生产环境联测；不在源代码中配置生产凭证，不能默认复用内部服务令牌。正式切换后禁止 V2.3 provider 跨协议领任务；回滚必须停新并清空/确认 V2.4 活动执行，不能把已授权工作交给旧轮询逻辑。
- 发布门槛：OpenAPI 语法和示例只是第一层；单元/PG竞争/MINIO实际读回/模拟真实 HTTP/Docker 多副本/真实同事模型接口/明确运行证据齐全才放行。实际 CPU/GPU 容量需干净 Linux/K8s实测，不能将本机受传输异常的诊断数据作为 SLA。

### 7.2 必测矩阵

| # | 验收场景 | 期望 |
|---|---|---|
| 01 | 15 POST、A5/B1/C8/D1，无 GET | A 獨立公開 browser key＋OAuth2 Proxy；B/D 私網 X-API-Key；C Bearer；D 校驗來源且不公開 |
| 02 | 跨队伪造、Admin、旧 attempt、伪造 callback | 业务 scope 与实际授权一致；禁止代报名/跨队下载，D 回调不能修改其他任务 |
| 03 | 图片点选/纠正、正点、尺寸、Mask/MIME/SHA | 保留 V2.3 校验 |
| 04 | 視頻跨 Pod、完整 prompts、propagationId、16幀、PTS/VFR、MP4 preview、expiry | 不可變共享資料、條件 create、故障／重試／owner 驗證，詳見 §1.7.3 |
| 05 | 上传不完整/owner fence/重复任务/输入过期 | 0 attempt、真实解码、原有幂等/权限保持 |
| 06 | 1/4/8 Worker、不同 AI replicas、global/source/worker cap | 同一 PG 锁控制许可，不依赖固定 Pod；0暂停，缩容/调低 drain |
| 07 | 同 requestId 被不同 Pod claim | 只有一个 executionId Granted；相同活跃 claim 重放、实际 GPU 只启动一次 |
| 08 | claim ACK 丢失、execute ACK 丢失、callback 早于 ACK | PG 真相优先，不重复执行/回退 |
| 09 | grant 与撤销未授权 dispatch 竞争两种时序 | 原子互斥：grant 先→保留许可；撤销先→迟到 claim 拒绝 |
| 10 | BUSY 清晰/迟到/混合 HTTP503 | 仅当前未授予明确 busy 重排，同 attempt、新 dispatchId、退避；未知不可直接释放 |
| 11 | 所有 Pod busy、持续5分钟及配置热调 | 不无限快速循环，有界退避、cooldown、告警，逾重試上限明確失敗；正常排隊不計 |
| 12 | Worker/POD 重启，已授权没回调、receipt缺失 | 保留许可，异常对账/人工确证，无假释放 |
| 13 | Callback重放/同事件不同内容/先 terminal 后 delivering | 一次且仅一次推进/释放；迟到无回归，矛盾 409 告警 |
| 14 | GPU计算结束但上传慢，前端仍 running | delivering 正确释放实际名额；尚未计算结束不得提前释放 |
| 15 | terminal marker已写、Callback 丢失 | overdue GET 仅指定 receiptKey，验证身份/manifest，与 callback 同事务幂等 |
| 16 | 部分/重复键、错 bucket、错误 SHA/MIME、只有6或7个对象 | 新 V2.4 image/video 正好8件，拒绝半套；receipt 本身非结果对象 |
| 17 | 非对称模型 6 正交＋等角、背景、方向、尺寸/MAE | 七真实PNG，iso 观察 +X+Y+Z，不对称模型实测；不得以 hash 不同假定方向 |
| 18 | V2.3 历史六图、V2.4 七图、job/detail availableViews、job/preview iso | 老资产合法显示六张，七张新结果验证完成后可读；不存在视角明确404 |
| 19 | MinIO/PG/HTTP失败、重复回执写入、资产保存/软删除 | 不接受部分提交、回执匹配后幂等，用户决定 CAS 原规不变 |
| 20 | 7张预览布局与前端18语言、Blob滚轮切换、无模型下载 | 旧前端路由回归，新版完整七视角，设备浏览 |
| 21 | 分割与生成共 GPU、健康检查、CPU阻塞、VRAM峰值 | 一个 Pod 同时最多1生成；分割按资源预算，轻量接口不被主推理阻塞 |
| 21a | 四個互動端點暫滿、前端退避 | BUSY 後成功／四次 BUSY／第N次非BUSY錯誤／取消、換素材或離頁；同 payload/ID，最多4次、僅最終提示，無 Job/Worker 副作用 |
| 22 | 实际可配置多 Pod 规模、网络中断、过载、长期运行 | 按实际 CPU/GPU 配置和部署规模实测，不承诺四副本固定；无超发、丢单、无界忙循环；另测正式30min/4h |
| 23 | V2.3/V2.4 版本切换/旧 Text Adapter | 无混合误调 receipt、旧任务有效接管/排空、旧结果兼容 |
| 24 | 既有尺寸/关节/组装/选择参赛、Render保护、七图适配 | 原功能与授权边界不退化，Render不为AI任务补造结果 |

联合验收时输出：双方部署版本/commit、真实副本数量、每 Pod CPU/GPU/Memory/实际锁上限、PG runtime config 快照、事件/名额审计、实际 P95/错误码及失败恢复结果。不得在文档状态为“候选”时声称已实现或部署。

**V2.4 安全加固補充：** 公開 Workshop API 可選擇 `X-Expected-Workspace-Id`（canonical、非 nil、全小寫 UUID），僅在不提供 `X-Workspace-Id` 的隱式隊伍範圍使用；兩者並存／重複／非法為403，有效 UUID 與官方當前預設隊伍不一致（含無可用隊伍）為409，要求重新取得 access/context。此標頭只檢查，不授權、不切換隊伍。JSON body 以20秒總接收期限、公共16／私有 callback 4 個接收槽控制慢速／不完整請求，超時 HTTP408，容量滿 HTTP429；接收槽於實際 handler 執行前釋放，與生成任務或長 I/O 無關。新 Text/Image 交付的靜態 PNG 不限制固定寬高或 RGB/RGBA 色彩模式；每張 ≤8 MiB、每軸 ≤8192、總像素 ≤16,777,216（沿用 Gallery 既有解碼預算），任務驗收與已儲存 AI 資產檢視共用實際解碼規則：拒絕 APNG、CRC 不符及 IEND 後殘留內容；原本私有 Render request-aware frame 規範不放寬。


### 工作台任務刪除與排隊取消（Workbench-only）

- `POST /api/workbench/v1/job/delete` JSON：`{"jobId":"<UUID>","expectedAttemptNo":1,"expectedPhase":"pending_review"}`；上傳失敗可填 0。回傳 data `{"jobId":"<UUID>","deleted":true}`。僅終態（upload_failed、failed、pending_review、saved、discarded），須隊伍寫入權限；已報名資產不可刪。成功立即自任務清單隱藏，保留 PG tombstone、request/attempt IDs 及 callback fence。重送同一刪除不復活。未保存的候選與中間檔交由現有 GC 精確 key 清理，顯式刪除不等待普通 90 日候選保留期但仍遵守 orphan grace；receipt 保持既有留存。已保存資產僅邏輯刪除，檔案及來源保留，組裝獨立 pinned 檔不受影響。
- `POST /api/workbench/v1/job/cancel` 同 JSON（attemptNo >=1，expectedPhase 必須 queued）；回傳 data `{"jobId":"<UUID>","attemptNo":1,"cancelled":true}`。只取消尚未獲得派送許可的 queued，標記 failed/QUEUE_CANCELLED、不可重試；可隨後刪除。對正在 dispatching/running/verifying 的工作不提供停止，無新增 Provider wire。競爭狀態、attempt 或 expectedPhase 不匹配回 409，已刪除原提交 requestId 不會新建任務。
- job/list、job/detail 的 `canDelete`、`canCancel` boolean 由後端依即時狀態、資產及寫入權限決定；前端顯示前述操作，正式呼叫仍在交易內重新檢查。
