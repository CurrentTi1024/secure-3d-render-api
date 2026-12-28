# Image2CAD V2.4 联合设计评审记录

原则：最小必要设计，生产级可靠性；每轮由架构与资深后端独立核对后联合汇总，按实际 findings 修订。评审通过不等于代码、真实模型服务或生产环境已通过。实现前至少五轮。

| 轮次 | 输入提交 | 架构/后端联合发现与修订 | 修订提交 |
|---|---|---|---|
| 1 | 22792eb7481d546aabde8f3fe7880e068a13583a | grant 同实例重放与原截止时间；BUSY CAS 完整重置、真实 GPU 释放、持久全局速率窗口、receipt 留存和切换保护 | 08e89c3836e82be53e22829376a7d74057d2bc8d |
| 2 | 08e89c3836e82be53e22829376a7d74057d2bc8d | 排空切换顺序；停止证据与交付验证分离；回调重送与永久错误处理；单次 running；JobSummary/Detail 实际视图；ACK schema；真实 render 总响应限额；source 身份与人工对账证据 | 9ff4d824ba5348d74a9df75a6616757bdf43fe4b、5bba6486e2fbfe9a40d102b413d225d9e4e2109c |
| 3 | 9ff4d824ba5348d74a9df75a6616757bdf43fe4b | 混合协议统一全局速率计费、锁顺序、持久 admission gate 与上传恢复、lease 无关的未授权撤销、已有 attempt 状态映射、配置修订与计数分离、失败交付 GC、窗口持久屏障及 migration 降级约束；9 表可保留 | 7dd788d41904febce4b5216e055b3f3aad735523、c81ee5a298aec8967955314036038176074de569 |

| 4 | c81ee5a298aec8967955314036038176074de569 | 旧版滚动窗口切换屏障、真实私网 workload 身份与代理隔离、MinIO IAM 边界、审计人工对账、优雅下线、资源与回调监控 | aced3fd2f889f63084a191dcaf4dc3294584e260 |
| 5 | aced3fd2f889f63084a191dcaf4dc3294584e260 | 两位审查者均认定可进入实现；严格 wire schema 与语义验收分离、降限自然排空不得误告警；架构/九表/14接口/兼容性无剩余阻断 | 62bb32764a505c8db0666528a6504c1fd87a3afb |

**设计 GO，生产发布 NO-GO（待代码及真实联调验收）**。正式服务需具备单 Pod 真实计算名额、独立分割能力、多 Pod session 共享 MinIO、真实内部身份授权、MinIO 条件写和 TLS IAM、官网权限、混合协议迁移、故障注入和 CPU/GPU/内存/延迟测试。七视角以不对称已知几何标定。尚未取得这些生产证据，不能宣称已无风险。

## 2026-12-28 視頻無狀態契約重新審查

| 審查面向 | 改善點 |
|---|---|
| 狀態歸屬 | 移除 provider current revision、objectId、lease 與 fence；完整 prompts 由前端按本地編輯序列保留，任意 Pod 重建推理。 |
| 一致性 | 來源／結果不可變；條件 create 指定唯一發布結果，重試同 requestId 同快照返回同一 propagationId；不同快照409。無持久 GPU session。 |
| 身分 | videoId 不再當認證；模型端驗證代理簽署身分，原片與結果綁定 owner，close 不能刪除他人資料。 |
| 業務邊界 | job/create 選定資料含 propagationId 及完整16 mask，API 驗證實際原片與 PTS；B execute/D callback 外層不變，不增加 PG 表。 |
| 交付風險 | 固定期限、close marker、有界候選與分段 mask、儲存故障 503；切換前排空舊視頻任務。尚無真實模型 repo／K8s 生產驗收證據。 |

發布門檻：按 §1.7.3 完成真實 provider 多 Pod、MinIO 原子 create、認證及故障注入。合成 fixture 或 schema 驗證不等於真實模型實作與性能已通過。


## 2026-12-28 互動 Mask BUSY 補充審查

- 四個互動端點使用唯一 HTTP200 429 / Image2CAD busy. / null 未受理結果；模型未開始推理／寫入，與正式 generation execute BUSY 完全分離。
- 前端初始 + 最多三次退避，保留原 requestId 及 payload，取消或切換來源停止；僅精確 BUSY 抑制中間 warning，其他失敗立即提示，不誤重送。
- 真實公司模型服務的容量門檻、快拒絕、多 Pod 與 GPU/CPU 共享壓力驗收仍待 provider；不把合成 fixture 誤列為正式上游實測。
