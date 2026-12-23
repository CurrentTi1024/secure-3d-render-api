# Render V2.4 联合审查记录

必须完成十轮实质独立审查后才实施运行时代码。每轮以已提交的文档版本为输入，记录发现及修订，不将自动 schema 校验等同于业务联调。正式上游及部署验收独立。

| 轮次 | 审查输入 | 架构/资深后端/Render 审查结果 | 修订与证据 |
|---|---|---|---|
| 1 | a490d768b5bd98e305f105d5e85260f5bfe92f88 | 真实接口对比发现 request-aware frame/pick/measure 审验缺口、原生7z兼容、link/joint ID与alias区别、相机重放、旧六视图兼容、缓存身份、完整性错误分类、JSON Unicode有限数、draft revision配对及保存UUID约束。 | MD 0cf7598591856b9f23e7c8adbb510bcba38fd58c；OpenAPI add9bc3da070bf1ceb998d7b8d93d79304e4b72e。真实 Windows Python jsonschema 校验 12 POST+1 private health GET、31 schemas、31 examples、6 nested multipart、12 negatives均通过。 |
| 2 | add9bc3da070bf1ceb998d7b8d93d79304e4b72e | 架构复核首轮问题已修正；补充逐通道成功 envelope、旧六视角空 points 兼容。 | 资深后端条件通过，补齐 legacy orbit/span/selected 输入条件、历史 pin SourceMeta允许空名称与实际单体类型、精确相机/边缘像素、raw part精确SHA。MD b7bf607f88eab804330c45c0f89ecf5665bcd77d；OpenAPI 3a756f92b6f4d0667aea37fb5384da5bbc021b06。 |

第3轮：以3a756f92为输入，架构/资深后端共同确认需统一边界像素公式与DPR/letterbox、同显示相机和 exact frame、代理几何与真实表面差异、URDF缩放下的中性基/原生SI/挂接、base dimensions无重复缩放及输出相机可重放范围。修订 MD 080a75b/3bedec15，OpenAPI bfeb8b219a9053124775849d7d7517c3cac2594c；轮2真实 schema校验仍12POST+1GET、31 schemas/31 examples/6 nested/12 negatives PASS。

第4轮：以bfeb8b2为输入；架构+资深后端发现inflight预占非native并行、响应缓冲释放早、MinIO下载前无独立I/O gate、native stall需安全drain/restart、aggregate顶点/visual/多pose内存、缓存实际上限/HMAC/TTL及抗锯齿4×成本。MD修订4f12a1679ce8225d45bb1aba41dde03cbd02626f。轮3 schema校验通过（真实Windows运行，31 schemas/31 examples/6 nested/12 negatives）。

第5轮：4f12a167，架构与资深后端核查实际loader/缓存/传输源码，确认 multipart options需strict原bytes UTF8、重复header/body拒绝；ZIP全路径/特殊文件/展开实际bounded read、7z子进程stdout上限与kill/reap、GLB accessor和XML/外部URL防护、native cache预算/授权、sanitized错误及私有cache权限。MD b41b4fa399b9e986ab19262e237887597c45d97d。

第6轮：以b41b4fa为输入；因实际slot.run与body timeout混同、hash offload取消、精确503完整性信号、整体deadline和stack retry、保存CAS后重放顺序发现可修正边界。MD 5106736ca822ffce44b0100347b0a6f582e7ed85；扩充 verifier 8c437c0989a31ee4219a191bf23fc13f89af91c1（真实Windows成功：12POST+1GET，31 schemas，31 examples，6 nested multipart，23 negatives，5 extra positives）。

第7轮：以5106736为输入，真实C/FE/save与PG锁审查发现跨editor epoch旧帧预览、量测同有效画布、超限时列表选择回退、source final CAS竞态、独立immutable assembly pins/GC、角色与published状态复验、C native不等比现有限制、每instance positional source metadata及verified alias dedup。MD 107e2e5c/7f8f37316c27ad816a0ceb29c8a84e803a97a7d2，schema11a2538659f691a95ad18d4dabee33a422deb3da。

第8轮：7f8f373，实际部署源码确认严格frame/旧客户端混合版本风险、/health与卡死监督、真实GPU fallback、旧六/七rollout/rollback、token轮换与业务code observability、真实容器资源/外部验收门槛。MD b8597e8d5f597a969cec92b51a0f0fae2bf875da。

第9轮：b8597e8d，资深后端与架构确定6个真实可执行发布gate，明确基线RPS/资源复现和已测/新验边界、精确display 1.2–1.5M、7z端到端、C原生等比例/R底层非等比算法界限、故障/回滚和真实外部上线条件。MD c833646e7cda779455b00560607d89f095ea9170。

第10轮最终双角色均在c833646e版本确认 GO：十轮真实发现及修订已闭环，未发现剩余P0/P1设计阻断。允许进入限定范围的runtime实施。绝不等同G1–G5实际测试已通过；G6正式上游/身份/TLS/IAM/资源/长soak独立外部上线门槛。

设计冻结时 Runtime 尚未变更；后续实现及验收另行记录。
