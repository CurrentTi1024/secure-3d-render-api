# Robotic Workshop V2.4 执行与验收清单

设计原则：最小必要设计，生产级可靠性。按阶段推进；设计先行、审查落实、代码/测试证据与生产发布门槛分别记录。不凭测试数量宣称没有潜在缺陷。最终仅对经验证范围合并 main；正式部署另须环境验收。

**最新狀態（2026-12-24）**：三倉 V2.4 已推送 main 並通過遠端 CI；API 5c4644e、Render 4370415、Frontend 31570cc。本機完整 API 290/290 通過。以下階段記錄為歷史驗收證據，不是未合併的最新狀態；正式 SSO、生成服務及目標環境仍待聯調。後續變更使用獨立分支交由使用者合併。

## 1. Image2CAD
- [x] 维护唯一现行 V2.4 MD、离线 HTML、OpenAPI；旧设计由 Git 历史提供。
- [x] 架构与资深后端五轮实质联合审查，逐项修订；见 review.md。
- [x] OpenAPI 14 POST / 40 schemas / 46 examples / 10 negative cases，摘要与对象键验证通过。
- [x] API：九表扩展 migration、共享 PG 配额/窗口、源/工作负载身份、dispatch/claim/callback、幂等、恢复、fail-closed、真实七视角、历史兼容。
- [x] Render：新私网七视角 route，保留既有六视角；Windows 与 Linux 实测，再与整个平台验证。
- [x] Frontend：共享预览组件、视角实际可用性、滚轮/历史资产、18语言、示范一致性。
- [x] 真 PG/MinIO 与合成上游 HTTP 端到端：并发、BUSY、丢 ACK、重复/迟到/恶意回调、上传/重试/发布/GC、冷却及切换、验证失败不超发。
- [ ] 实际同事端、生产私网权限、真实多 GPU Pod、性能与灾难恢复属于外部上线门槛；不将本机 mock 当成实测同事服务。

**Stage1 实际验收证据（本机隔离分支，未合并 main）**：API runtime c9e02a3ff86cf21872e1a8c87ca377031545248b、测试 13b9c9f93506cb6f1c8b91469a85bf9d0a381e5e；实测 PostgreSQL 42通过/1跳过、API单元与接口26通过/2跳过（最终集成另测），真实 HTTP+PG+MinIO callback故障注入1通过/6.54s，真实 PG+MinIO+Linux VTK模型导入/七视角/组装/迁移与完整性4通过/14.67s（无跳过）；Render 69ffd6e375e745470cd1785ab9f8bb3ec987621d，Windows 158/158，Linux Docker 1CPU/2GiB 158/158；FE f83d23dc3ceae3b76afbba9a55d0351fdcea2a54，43 units/4组浏览器测试、18 locales和live demo验证。所有测试专用容器已清理；真实 AI 同事服务、正式网关与生产配置尚未联调，callback 仍默认关闭。

## 2. Text2CAD
- [x] 盘点现有 text-create、worker adapter、PG/MinIO、GLB/URDF ZIP 格式与限制。
- [x] 独立完整 MD/HTML/OpenAPI，与 Image2CAD 章节、HTTP POST/envelope 一致；平台、worker、provider、共享 callback 职责；七 views + 模型 + 私有 receipt。
- [x] 仅 Text source 的全域生成请求上限（API key 容量可配置），不加入每 Pod 单任务限制；占用到真实计算请求停止，异步 callback；实际来源认证、明确 busy/限流与异常恢复。
- [x] 联合审查 Image+Text 共享 PG/MinIO/API；是否需要迁移或字段变更须给出必要性，禁止无意义新表。
- [x] 审查通过才改三个仓库；运行单元、实际 PG/MinIO、模拟上游多并发、异构 GLB/URDF ZIP、Unicode prompt、旧资产兼容、浏览器验收。

**Stage2实际验收证据（本机隔离分支，不合并 main）**：API runtime `91f0ab04afe36e793b4cd2bafca02c85b0576698`，最终测试 `19db7f26717d3003a463e9fe1760abba73fa5d60`；真实PG回归44通过，API focused31通过/2 opt-in skip（修复前），Unicode wire回归21通过/1 opt-in skip；最终真实双来源HTTP+PG+MinIO 2通过/10.84s，覆盖两Text同时授权同worker（per-worker cap0仍允许）、shared global/source caps/rate、BUSY/429/revoke、跨来源、GLB/真实URDF ZIP及7图、schema与语义错误分离、Unicode、独立gate/rollback/migration；FE `6631e405eff514e0c32f9ae6a10b94c7e7aa9a2b` 46单元+类型/构建、18真实浏览器locale、Text实际浏览器模拟后端流程、Image及6/7、demo回归均通过；Render沿用Stage1真实GLB/URDF+7已验收，无不必要代码变更。隔离容器已清理。正式AI实际生成服务/正式身份与key容量仍外部验收，默认旧协议，禁止假报PROD。

## 3. Render Service
- [x] 完整实际路由及调用方盘点、独立契约 MD/HTML/OpenAPI；模型载入、几何、姿态/关节、尺寸、量测、组装、预览/编辑帧、安全响应、面数/资源/超载、错误与回退。
- [x] 真实架构流程与数据 schemas（最终31例/6 multipart/23反例/5额外正例通过）、请求响应例、权限、MinIO 私有资产、可观测性、容量、API 与 FE 调用关系。
- [x] 十轮不同侧重点实质审查（契约、几何、性能、资源/负载、缓存、资产安全、网络完整性、用户交互、部署故障、最终集成）；逐项记录修订。
- [x] 审查通过后实现三个仓库；真实 GLB/URDF 边界、多模型压力、内存 CPU、异构格式、图像质量、pick/measure、状态一致性。
- [x] 保留 GLB 裁切/挖孔独立实验分支（本次未混入主线，不等于该实验功能已完成），未经批准不混入主线；明确降面预算与实测依据。

**Stage3当前证据（本机隔离分支）**：10轮设计评审最终GO c833646e / OpenAPI11a2538 / review54636de / HTML a21ab9b，schema31例+6 nested+23反例+5额外正例通过。真实代码候选 API b531605ee49d04b7dc4e42940617e895e04af851（含 editor、transport strict、flag0兼容、QA tests）、Render 0de9be9a8244cedc310a18b0d3792e920a786b5c（174 Windows、Ruff、真实OSMesa llvmpipe启动）、FE 9e1786b94cb347f92aa719de84accf6cec4891d8（48单测、构建、18实际语言、Chromium实际故障注入/精确画面/量测/七图/15组视觉截图）。真实PG16+MinIO+CPU VTK Docker集成6/6：精确/选中/距离/真实错误/源及目标CAS/历史receipt/独立pins/rollback；原生归档+composed+PG平台+Image/Text实际HTTP回调5/5；容器已清理。G5实际同负载复现：4 replicas ×1CPU/1GiB/inflight1，1,996,570原面→983,040显示面，冷启动6.66–7.32s；1RPS/60s 60/60, p50/p95 1067/1444ms, CPU63.09core-s，零busy；2RPS/90s 177/180有效图、3受控503，成功1.954 RPS，p50/p95 1223/1856ms，CPU209.262core-s，无OOM/其它HTTP或连接错误。cgroup峰1024MiB（触限无内存余量），RSS峰837.36MiB。1GiB不可视作安全生产余量，建议申请2GiB并在目标生产条件重新压测；2RPS仍非零拒绝，不能宣称SLA或2GiB提速。真实native timeout/stall注入503无integrity marker、readiness503/新请求busy、后恢复；测试证据Render1255c56（仅文档/测试harness，runtime0de9be9）；G6正式外部未测；未合并main。

## 4. 其余 Workshop API
- [x] 盘点所有业务路由并排除前三文档，涵盖工作台/组别/权限、我的模型、导入、保存覆盖、软删除、Robot Library、common config、参赛选择、工作台统计、运维、共享 binary。
- [x] 独立完整契约/时序图/OpenAPI，严格审查安全、事务、幂等、版本覆盖、分页、国际化、浏览器路径、运营。
- [x] 审查后代码与 migration，整合自动化测试和真实场景、性能验证、文档 ERD/状态机/七服务架构图一致。
- [x] 全仓最终集成，CI 与本机 E2E 证据、无未解决阻断级问题、无任何密钥/敏感数据泄露；推送三个仓库 main，复核远端 SHA。未完成外部联调的生产模式默认关闭。

**Stage4真实本机验收记录（2026-12-24）**：候选API e05758fad19b067c2725cf86b5a868a53030ac78（0007、新增metadata/上传保护、编辑器实时scope与测试fixture修正），Render 1255c56a2345984a050f7ba7539eedf015aa86db。实际独立Docker PostgreSQL、MinIO、CPU VTK 联合验收38/38：Stage4 3项/10.03s；Stage1–3综合回归6项/37.18s；PG schema、migration与generation 29项/30.84s。覆盖两份API/DB实例交错的权限观察、撤销和再次授权、旧Principal拒绝、目录草稿/配置字段隔离、真实损坏ISO和缺少role拒绝、畸形multipart、源模型依赖、两生成回调与数据库并发。前端605a6034144f3ea18ce8f811986e11621b3bab1d：49单元、TypeScript/Vite、实际Chromium UI及18语言通过。四份OpenAPI验证器一次连续通过。此前旧合成fixture缺少admin_grant_id，测试修复后全套重测通过，生产授权未放宽。真实官网、客户机器/正式GPU服务、部署环境压测仍为G6。该记录为中间验收快照；最终验收见下方。

**真实浏览器联合验收：** Frontend 352b5d85e580dcd382216646b0e8ca96575a571c（runtime 605a603，新增可重复测试与CI），使用已构建生产页面 Chromium→实际 Backend API c4ab664→PostgreSQL/MinIO/CPU VTK，71 次规范POST，4.132s；只有官网SSO身份是测试替身。验证管理员上传、厂商/分类、安全草稿与七张512×360真实视角图；普通用户403；发布/撤回 revision 0→1→2；普通用户实际上传、改名、软删除 revision 0→1→2；浏览器没有接收GLB/URDF原檔。前端49项单元、生产构建、18语系与新增CI测试通过。

**流水线防退化：** API CI将Render固定到1255c56并运行旧V2.3契约及四份V2.4 machine verifier；在一次独立临时PG/MinIO/CPU VTK运行中执行全部release suite，JUnit必须无skipped/error/failure。第一轮173通过、3失败（Windows子进程读取UTF-8误用GBK两项、旧缓存测试少interactionProxy一项）；仅修正跨平台测试编码及测试请求（c650b92/f4a17ae），未放松生产协议及运行代码，完整重跑。历史local demo raw /internal/{op}测试并非当前生产canonical POST协议，不能代替现行端到端验收。
**最终本机释放门槛（2026-12-24 03:21 UTC+8）：** 原样运行已更新的CI release verifier，176/176通过（122.11s），JUnit零failure、error、skip。实际API f4a17ae262904d9d3fdaa40b2d01c673ee2edbde，Render 1255c56a2345984a050f7ba7539eedf015aa86db；使用独立真实PG/MinIO/Linux CPU VTK（1CPU/2GiB，固定依赖镜像与真实源码绑定）、合成HTTP上游、原生7图、HTTP ingress/retry、dense及元数据、权限和并发。初次3项失败均为测试跨平台编码/请求契约问题，修正后针对性3/3（12.14s）再完整重测。所有测试容器OOM=false，且已清理；仅TestClient已知弃用警告。独立四API machine verifier及V2.3 146 assertions、完整Ruff均通过。真实浏览器合并门槛亦通过。CI定义已升级；尚未假称远端GitHub Actions运行成功。此版本符合本机代码交付门槛，正式上游/SSO/目标环境仍需G6。

## V2.4 增量：Prompt Check 和三倉獨立契約加固
- [x] 固定 URDF／一鍵品質檢查契約、跑步機器人動效示意、OpenAPI 機器驗證。
- [x] Backend 75秒品質檢查、冪等／權限／逾時／無DB連線等待／新 URDF，Frontend100秒與18語系、Demo。正式 checker 缺失禁止新提交。
- [x] 獨立三倉 Review 確定性缺陷修復與完整實際驗收；GLB裁切獨立 feature 合併前驗證，實體挖空研究不開放。
- [x] 主分支最終CI及SHA核實。

## 2026-12-24 最終整合驗收

- [x] 獨立三倉 Code Review 的已確認 P1/P2 修正、固定 URDF Prompt Check、GLB 表面裁切與 0008 短期意圖資料表均已整合；Prompt Check 不新增資料表。
- [x] 實際完整 API Release Gate：API runtime `4dadbb5d192c4d9ca8bf8d0112c9b451fe7cd8d6`、Render runtime `a425321901549a9c835d73e09bbcb334d4dfab75`，本機 Linux Docker 1CPU／2GiB、真 PostgreSQL、MinIO、CPU VTK 與合成 HTTP 生成上游；**290/290，178.66 秒，零失敗、零錯誤、零跳過**。含實際 12 秒 Prompt Check 等待、其他 API 可用、PG pool checkout=0、未通過無 Job、實際短期限注入逾時後同 requestId 併發重試、固定 URDF ZIP 和七圖交付；保留獨立 RGB/RGBA、PNG 完整性、範圍及裁切 CAS 回歸。已知 TestClient 棄用警告不等於運行錯誤。
- [x] 真實 built Chromium（Frontend `a1023801e22aa1e3cf194c9c43510fac64f73e32`）：Prompt Check 實際合成私網上游等待 10 秒、機器人動畫及減少動態效果、品質不足原文保留、修改後入列、人為遺失實際成功收據後同 ID 重放同一 Job、隱式隊伍範圍；6 次正式格式 POST。GLB 裁切聯合實際 API／PG／MinIO／VTK：28 次 POST、revision 1→2、12→20 面、七張實際畫面，無原始模型下載與瀏覽器錯誤。
- [x] 精確整合 Render runtime 另行執行兩次 Linux 原生無網路實測：100 萬面、4M unique／8M expanded 紋理像素、CPU1／2GiB，平面 822,156 面（preview 4.475s／derive 2.422s；cgroup 峰值 1,109.8MiB）、曲柱 948,058 面（4.542s／2.428s；峰值 1,138.2MiB）；來源 SHA 與紋理／材質不變、輸出 digest 驗證、OOM=false。這是合成模型，不代表正式 Fab corpus 或量產 SLA。
- [x] 五個此次隔離測試容器均 OOM=false、已按擁有者清理；介面合約檢核及 Ruff 通過。測試版本後僅整合文件與測試證據。
- [ ] 真實公司 SSO／兩套正式生成上游／目標 K8s、GPU、Ingress/RPS 與長測為獨立正式上線門檻。新 Text 必須同時配置 Prompt Checker 與 callback_v24；無法檢查或無新協定不得入列。GLB 表面裁切預設啟用且需 Render Linux ≥2GiB bounded cgroup、單 native admission、合法資產；實體挖空仍是獨立可行性研究，未提供生產路由。不得將本機合成驗收冒充外部正式聯調。

機器可讀完整整合證據：`Workshop_V2.4_Final_Integrated_Verification_20261224.json`。


## V2.4 唯一版本整理驗收（2026-12-24）

- [x] 移除過時 V2.3 與分段草稿，只保留 V2.4 設計、部署範例及一套 release workflow。舊資料的 Alembic revision、receipt mode、六圖資產保留；receipt schema 與 SQL 約束驗證移到測試 fixture，不作為現行設計。
- [x] V2.4 主程式入口改為 `workshop_api.bootstrap`，公開／私有 route、PG schema head 0008、資料和必要相容行為不變。部署文件已更新命令與 exact-match ingress、Prompt Check／callback 切換條件。
- [x] 當前 OpenAPI route union 對照實際掛載：30 個 POST（包含私網 callback 與 4 個 surface cut 路徑；readiness 不在應用 OpenAPI schema）。四份 OpenAPI schema／example verifier、Surface Cut OpenAPI validator、legacy receipt fixture 的完整 validator、Markdown 本地連結與 Ruff 均通過。
- [x] 實機完整 release gate：此次 cleanup 實作（commit `7a7029b` 之工作樹，測試啟動時尚未提交）與 Render `4370415de0dfc72d3b7bf9735376f2a605ef4502`，獨立實際 PG16、MinIO、Linux CPU VTK（1CPU／2GiB），**291/291，227.15 秒，無失敗、錯誤、跳過**。新增 head SQL rollback-only fixture 驗證；三個暫時容器 OOM=false 並已清理。後續 `66b2dda` 只移除無引用的 staging-only Robot Library binding 及補上 README 保留理由；未修改任何可達執行路徑。
- [ ] 正式外部服務、公司 SSO、部署環境與網路、長時間效能驗收仍是獨立門檻。這次分支整理不等同正式發佈；公司自行合併。


## V2.4 一鍵 Compose 跨倉複核與驗收（2026-12-24）

本次唯一版本仍為 V2.4；三倉同一功能分支 `feat/workshop-v24-compose`，以上既有 cleanup 分支為基準，不改 main、不重寫 migration 歷史。詳見 [Compose 操作與正式切換](../../deploy/v2.4/compose.md)。以下區分本輪實際測試與既有歷史驗收。

### 第一輪：契約與實際路由

- [x] V2.4 Image/Video、Text+Prompt Check、Render、Platform 四份 OpenAPI 及 surface-cut 現行驗證全部通過（14/9/12/16 POST，Render 私有 GET health 另計；不同合同間有共用路由）；API 現行組合 router 30 POST 與合約 union 完全相同；receipt-v23 146 斷言僅為在途相容回歸，不是新接口。
- [x] 通過 39 項 API 安全邊界、現有 Prompt Check 和 callback unit、30 路由 inventory；Ruff clean。未修改 PG schema、MinIO key 或公開 request/response schema。七視角、URDF ZIP 固定輸出、公開 `POST job/text-create` 先檢查後建 Job 的設計仍不變。
- [x] 保留必要 migration、舊 receipt recovery 及其回歸，不保留另一套 V2.3 設計；本次新增的合成 provider 僅從 `tests/compose` 掛載，不打入正式 API image。

### 第二輪：部署、信任邊界與設定

- [x] Docker Compose v5.3.1 解析兩個模板；local 10 服務（5 核心 + 2 storage + 1 init + 2 explicit fixture），company 僅 5 核心、無本機 PG/MinIO/init/provider；唯一 Web host port，Backend private、callback 源 `/32` 不重疊。API、workers 啟動不執行 migration，local-prepare 嚴格限定本機 service/DB/bucket。既有外部 schema 由 DBA controlled migration、preflight/roster 與兩源切換。
- [x] 本機 Compose plaintext 例外精確限 `postgres:5432/robotic-3d-workbench`、`minio:9000/workshop-local`；僅合成 fixture mode 許可明確 RFC1918 IPv4 HTTP browser origin，必須同時使用合成身份與兩個指定 fixture provider origins；禁止使用 fixture mode 呼叫真實外部服務。正常公司路徑必須 HTTPS/TLS、官方 identity adapter、外部 gateway 授權，Web 永不代理 callback/Render/receipt/private health。
- [x] 配置初始化工具 `scripts/init-local-compose.py --host <LAN_IP>` 不掃描網路、不同 host 由運營者決定；產生隔離隨機憑證，拒絕覆寫已存在 `.env`；測試 5 core 同名分支即可由同一 compose 啟動。Node/Render image contexts 可切換；本機 MinIO source-built tag 已在本機可用，官方 registry pull 本機回應 401，未當作成功驗收。

### 第三輪：最新三倉完整端到端

- [x] 首次實際瀏覽器 Image/Video `job/create` 露出前端 application/json Blob 的 filename="blob" 被 API parser 當非法 metadata；已修正只接受 `selection` 且 MIME=application/json 的 filename，仍限大小、拒重複/非法 JSON/未知欄位、不得作路徑，兼容舊純欄位。8/8 wire 回歸通過，實際 PG-backed 流程改為 Blob，現行 MD/HTML/OpenAPI 同步。
- [x] 最新 API runtime `835eaf990617b1c381412788a5ed64d2aacae221`、Frontend `1829b88137ad13d3b844f8ed2a07e248d149f84b`、Render `4203b0395da4cfd77d0b68c301ebdcf728cb8534`，本機 Docker Compose + 真實 Chromium，12 checkpoints / 82 canonical POST / 21 HTTP boundary checks，PASS、0 JS errors、0 原始模型下載。Text Prompt Check reject/accept 和 URDF 七視角關節覆寫；Image SHA/segment/create、GLB 七視角尺寸覆寫；實際 MP4/FFprobe PTS、20 frame、16 masks、七視角與廢棄；混合組裝保存/重開；provider fail、同 Job attempt 2 retry 與相同 requestId replay、私有路由與未授權請求 denied。
- [x] 外部儲存模式以獨立啟動的 disposable PG/MinIO stand-in（不由 app Compose 啟動 PG/MinIO/local-prepare，app 7 容器含 2 synthetic providers；正常公司 profile 5 服務）跑相同完整鏈。13 checkpoints / 93 POST / 26 HTTP boundary checks PASS、0 JS errors/0 binary leaks；另有實際 GLB import/七向 preview/soft delete 與 library facets/unlisted 可見性；透過實際 gateway 重送已接受 Text requestId，回同一 Job 且 matchingJobs=1。測試 purposely 使用隔離 fixture plaintext aliases，**非公司真實 TLS/資料/AI service**。
- [x] Docker Desktop 本機直接 LAN publish 未成功；實際 private IPv4 URL 通過只綁指定 IP 的短期 fixture TCP relay，內部 Web loopback health 成功。未改防火牆，未聲稱另一台同學電腦已連線。正式 LAN gateway 使用配置 IP/domain，Web origin 與容器 private DNS 分離。
- [x] 最後一次完整 API release gate，實際 PG16/MinIO/Linux CPU VTK（1CPU/2GiB），API `835eaf990617b1c381412788a5ed64d2aacae221` 與 Render `4203b0395da4cfd77d0b68c301ebdcf728cb8534`，**299/299、190.49 秒、零失敗、零錯誤、零跳過**。唯一已知 TestClient httpx deprecation warning；8 個新 Blob parser 測試納入全量 gate，實際 PG-backed generation 使用 Blob。三容器 OOM=false，已清理。另有 39 項 focused 及 5 synthetic provider 測試與兩種 Compose 靜態配置 gate。遠端 CI 固定最新 Render SHΑ，測試用 loopback 僅隔離 regression，不是使用者啟動地址。
- [ ] 公司 SSO/正式 AI handlers/外部 ingress、TLS 及目標容量仍是外部 qualification，合成資料不得推定正式 PROD 通過。

可追溯機器驗收：[Compose 驗證 JSON](Workshop_V2.4_Compose_Verification_20261224.json)（已去除 private IP、生成 Job/Asset ID 和憑證）。


### Admin 平行唯讀查詢：PostgreSQL snapshot retry（獨立修正分支）

- 修正範圍僅 config/query、asset/list 的 REPEATABLE READ 唯讀交易。並行官網 Admin observation 或 roster 更新可能使 SELECT FOR SHARE 遇到 SQLSTATE 40001。整個失敗交易 rollback 後才最多重試 2 次（10/20 毫秒）；沿用原 Principal、重新驗證相同 grant_id／workspace roster，維持一致 count/page/facets。其他 SQLSTATE、權限拒絕、mutation、逾時不重試；耗盡仍按原 503 規格失敗。
- 不改動既有 watermark、stale positive 與 revoke/regrant 安全語意、不放寬 Admin 權限，也無 API 或資料庫 migration 異動。
- 真實本機 PostgreSQL：既有 3 角色／watermark 測試與新增 3 組並行 read retry 全數通過。每組 4 個真實 ASGI 查詢先建立 REPEATABLE READ 快照，另連線更新角色後各取得實際 40001，重新檢查相同 grant。正常續期 4 筆 code 0；撤銷、撤銷再授權各 4 筆 code 403，data=null。另測 6 輪 ×4 筆正常官網 adapter 並行請求無 HTTP 503（舊觀察值仍可依設計 fail-closed code 403）。
- 獨立本機重點回歸 100 passed、1 個既有 S3 opt-in skip；真實 PG 6/6。完整 release gate（API 2424262156d98c7d08c4e23ac1d886c1859c5299、Render 4203b0395da4cfd77d0b68c301ebdcf728cb8534）使用實際 disposable PG16/MinIO/Linux CPU VTK 1CPU/2GiB：332/332 通過（161.50 秒），零失敗、零錯誤、零跳過；三容器皆 OOM=false 且全部回收。非公司正式服務聯調。

## 2026-12-26 多輪 PromptCheck 現行契約

既有 2026-12-24/25 測試證據只證明當時的單輪版本；最新以 Text2CAD_API_v2.4.md / OpenAPI 為準。新公開 text-create 傳 conversationId、requestId、name、messages、locale；私網只傳 requestId、messages、locale。migration 0009 保存短期可信對話摘要及最近回覆，只有最近 confirm＋Y＋passed 建立 Job。實際聯調、測試與發布證據在本次整合後另行記錄，不以舊測試宣稱新契約通過。
