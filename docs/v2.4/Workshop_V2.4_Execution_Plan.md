# Robotic Workshop V2.4 执行与验收清单

设计原则：最小必要设计，生产级可靠性。按阶段推进；设计先行、审查落实、代码/测试证据与生产发布门槛分别记录。不凭测试数量宣称没有潜在缺陷。最终仅对经验证范围合并 main；正式部署另须环境验收。

## 1. Image2CAD
- [x] 保留 V2.3，提供完整 V2.4 MD、离线 HTML、OpenAPI。
- [x] 架构与资深后端五轮实质联合审查，逐项修订；见 review.md。
- [x] OpenAPI 14 POST / 40 schemas / 46 examples / 10 negative cases，摘要与对象键验证通过。
- [ ] API：九表扩展 migration、共享 PG 配额/窗口、源/工作负载身份、dispatch/claim/callback、幂等、恢复、fail-closed、真实七视角、历史兼容。
- [ ] Render：新私网七视角 route，保留既有六视角；Windows 与 Linux 实测，再与整个平台验证。
- [ ] Frontend：共享预览组件、视角实际可用性、滚轮/历史资产、18语言、示范一致性。
- [ ] 真 PG/MinIO 与合成上游 HTTP 端到端：并发、BUSY、丢 ACK、重复/迟到/恶意回调、上传/重试/发布/GC、冷却及切换、验证失败不超发。
- [ ] 实际同事端、生产私网权限、真实多 GPU Pod、性能与灾难恢复属于外部上线门槛；不将本机 mock 当成实测同事服务。

## 2. Text2CAD
- [ ] 盘点现有 text-create、worker adapter、PG/MinIO、GLB/URDF ZIP 格式与限制。
- [ ] 独立完整 MD/HTML/OpenAPI，与 Image2CAD 章节、HTTP POST/envelope 一致；平台、worker、provider、共享 callback 职责；七 views + 模型 + 私有 receipt。
- [ ] 仅 Text source 的全域生成请求上限（API key 容量可配置），不加入每 Pod 单任务限制；占用到真实计算请求停止，异步 callback；实际来源认证、明确 busy/限流与异常恢复。
- [ ] 联合审查 Image+Text 共享 PG/MinIO/API；是否需要迁移或字段变更须给出必要性，禁止无意义新表。
- [ ] 审查通过才改三个仓库；运行单元、实际 PG/MinIO、模拟上游多并发、异构 GLB/URDF ZIP、Unicode prompt、旧资产兼容、浏览器验收。

## 3. Render Service
- [ ] 完整实际路由及调用方盘点、独立契约 MD/HTML/OpenAPI；模型载入、几何、姿态/关节、尺寸、量测、组装、预览/编辑帧、安全响应、面数/资源/超载、错误与回退。
- [ ] 真实架构流程与数据 schemas、请求响应例、权限、MinIO 私有资产、可观测性、容量、API 与 FE 调用关系。
- [ ] 十轮不同侧重点实质审查（契约、几何、性能、资源/负载、缓存、资产安全、网络完整性、用户交互、部署故障、最终集成）；逐项记录修订。
- [ ] 审查通过后实现三个仓库；真实 GLB/URDF 边界、多模型压力、内存 CPU、异构格式、图像质量、pick/measure、状态一致性。
- [ ] 保留 GLB 裁切/挖孔独立实验分支，未经批准不混入主线；明确降面预算与实测依据。

## 4. 其余 Workshop API
- [ ] 盘点所有业务路由并排除前三文档，涵盖工作台/组别/权限、我的模型、导入、保存覆盖、软删除、Robot Library、common config、参赛选择、工作台统计、运维、共享 binary。
- [ ] 独立完整契约/时序图/OpenAPI，严格审查安全、事务、幂等、版本覆盖、分页、国际化、浏览器路径、运营。
- [ ] 审查后代码与 migration，整合自动化测试和真实场景、性能验证、文档 ERD/状态机/七服务架构图一致。
- [ ] 全仓最终集成，CI 与本机 E2E 证据、无未解决阻断级问题、无任何密钥/敏感数据泄露；推送三个仓库 main，复核远端 SHA。未完成外部联调的生产模式默认关闭。
