# Text2CAD V2.4 联合设计评审

| 轮 | 审查输入 | 实质发现／修订 |
|---|---|---|
| 1 | e9ce18ea905b8d419bafc4bf9627d677fca397f8 | 架构/资深后端均认为九表足够。实际生成 ZIP 验证器不支持 DAE/OBJ，严格真实 ZIP 防止伪装 XML；固定512×360单帧RGB/RGBA、非空alpha；跨 Pod API key 配额由 provider 保证；共用 D 先校验不重叠来源身份再 source schema；Image ZIP wire422/no release；Text MIME 错配为语义交付失败；Group gate 与全域窗口完整历史；Text 聚合并发、不持久占用 Worker 业务额度；Text 不设媒体 expiry，限制非法 format Unicode 边界。 |
| 2 | 845724c44268a42acbf6edc3157c268cd93189d5 | 独立架构复核确认14/8路径及共用5个公共任务+callback 的公共 schema 一致；来源 Artifact schema 分开。实际 ZIP、安全沙箱、key 额度、授权、恢复及 migration 澄清已修订。最终资深后端复核亦确认 GO：严格 source wire schema、九表、Text 聚合并发、gate/窗口及联合生产门槛无剩余设计阻断。 |

机器契约本机 Draft 2020-12 验证实际通过：Image 14 POST，40 schemas，46 examples，10 negative；Text 8 POST，22 schemas，28 examples，12 negative，Unicode（中文/日文/emoji/组合附标与 CR/LF/tab）、32000边界及中文 SHA256 精确匹配。真实 provider/正式网关、API key 容量等为独立外部发布门槛，不以 schema 校验代替业务实测。

## 2026-12-24 Prompt Check 增量聯審
- 使用者決策：新 Text2CAD 固定 URDF，不顯示格式選擇；品質檢查 10–60 秒，單次提交、可愛機器人追逐 CAD 方塊動畫、未通過原地修改。
- 獨立資深 API/Frontend 審查：不新增公開 check/token/table；後端 75 秒硬期限、前端100秒、Gateway≥90秒，無 PG/生成許可等候，原 Job 收據優先且只在通過後原子建立。既有 GLB 受理相容，新任務固定 URDF。
- 機器驗證：9 POST、25 schemas、33 examples、18 個反向 payload，已驗證 Unicode 及既有 checksum。不代表正式生成／檢查服務已聯調。

## 實際聯合驗收（2026-12-24）

完整 API `4dadbb5d`／Render `a425321` 290/290 通過；真實私網 HTTP 合成 Checker 12 秒期間其他業務 API 可回應、PG pool checkout=0、未建立 Job，逾時後同 requestId 併發重放只建一個 URDF ZIP Job、七圖實際交付；失敗或無 Checker／無 callback_v24 均 fail closed。Frontend `a1023801` 以真實 Chromium 10 秒等待驗證動畫、低動態偏好、退回建議後修改、入列及遺失實際 Job 收據後同 ID 安全重試（6 POST）。正式 Checker／生成服務、SSO及目標部署尚待共同聯調。

## 2026-12-26 多輪 PromptCheck 契約替換

使用者確認原生 messages、明確 stage / passed / feedback string、18 語系、Markdown single/multi 選項與 Y/N 最終確認。前端維護完整歷史，後端以 0009 短期可信對話摘要及最近回覆驗證，避免竄改或越過確認。舊單輪執行證據為歷史驗收，不適用新契約；最新規格以 Text2CAD_API_v2.4.md 與 OpenAPI 為準。
