# Text2CAD V2.4 联合设计评审

| 轮 | 审查输入 | 实质发现／修订 |
|---|---|---|
| 1 | e9ce18ea905b8d419bafc4bf9627d677fca397f8 | 架构/资深后端均认为九表足够。实际生成 ZIP 验证器不支持 DAE/OBJ，严格真实 ZIP 防止伪装 XML；固定512×360单帧RGB/RGBA、非空alpha；跨 Pod API key 配额由 provider 保证；共用 D 先校验不重叠来源身份再 source schema；Image ZIP wire422/no release；Text MIME 错配为语义交付失败；Group gate 与全域窗口完整历史；Text 聚合并发、不持久占用 Worker 业务额度；Text 不设媒体 expiry，限制非法 format Unicode 边界。 |
| 2 | 845724c44268a42acbf6edc3157c268cd93189d5 | 独立架构复核确认14/8路径及共用5个公共任务+callback 的公共 schema 一致；来源 Artifact schema 分开。实际 ZIP、安全沙箱、key 额度、授权、恢复及 migration 澄清已修订。最终资深后端复核亦确认 GO：严格 source wire schema、九表、Text 聚合并发、gate/窗口及联合生产门槛无剩余设计阻断。 |

机器契约本机 Draft 2020-12 验证实际通过：Image 14 POST，40 schemas，46 examples，10 negative；Text 8 POST，22 schemas，28 examples，12 negative，Unicode（中文/日文/emoji/组合附标与 CR/LF/tab）、32000边界及中文 SHA256 精确匹配。真实 provider/正式网关、API key 容量等为独立外部发布门槛，不以 schema 校验代替业务实测。
