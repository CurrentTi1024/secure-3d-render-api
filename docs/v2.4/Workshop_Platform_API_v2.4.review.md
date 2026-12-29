# Workshop Platform V2.4 联合设计审查

| 环节 | 版本 | 实际发现、结论与修订 |
|---|---|---|
| 初审（架构+资深后端） | 2fd172774a522c16b423697ed2d40458da365f1b | P0：乱序官网Admin正向/负向观察可恢复已撤权限；P1：所有Admin最终事务与workspace read roster重检、公共config任意JSON泄露、显式unlisted素材管理员检视防间接泄露、缺失iso404且损坏descriptor502、真实manifest与metadata、slow/duplicate multipart、runtime独立drain和source+global rate、scope内最新receipt、canonical UUID。MD af6d166/5f878e6，OpenAPI96096a8。 |
| 复审 | 96096a8bd7755593e89f31a865390226de8985e2 | 架构GO，后端条件：同表明确最小观察水位算法。复用9张domain tables，新增一个observed_at列；记录数据库verify开始时刻，actor锁，先否决旧观察，未见active负观察仍留有限墓碑；effective_admin决定Principal，真实官网新鲜/单调claims独立G6。 |
| 最终确认 | 9f830973d4a9a6252415e59477331e9ba1486b93 | 两角色最终GO，所有已知设计阻断修复。待Stage3 G5实际验收结束后再实施Stage4代码；不能将设计GO称作正式上线。|

机器候选初验真实Windows jsonschema：16 POST（15公开认证+1内部），35 schemas，47 examples，14 negatives，PASS。最终schema调整后再跑。真实官网SSO、registration、AI服务、正式私网安全与长压测是外部门槛；没有新增虚构的报名接口。

## 2026-12-29 08:21 最新審查

影片正式生成改為恰16組實際來源影格與最終 mask；詳見 [Image2CAD 三輪獨立設計審查](Image2CAD_API_v2.4.review.md) 最新章。重用既有 job/create、execute/callback、assets.source_material、file_ops 與 GC；不增表、不存原影片或 PromptCheck 對話。查驗 ordered multipart、完整 ZIP/selection 發布、TTL 與確切 key 引用保護；成功未決定的 pending_review 保留候選與來源直到明確決定，接受／軟刪長期保留，discarded 依舊 GC。正式 provider、同版部署及真 PG/MinIO/Browser 驗收不能以歷史 CI 代替。
