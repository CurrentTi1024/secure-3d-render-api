# Robotic 3D Workbench · 2026-12-27 日期分支驗收

此為最新日期功能分支的證據，不是正式上線證明。主分支未合併。

| 範圍 | 實際結果 |
|---|---|
| PostgreSQL / local RBAC | 真實隔離 PostgreSQL 17、migration cutover、角色 API、新舊角色授權世代、並發與唯讀；最新短 prefix 核心回歸 192/192 通過 |
| 真實 PG 生成 HTTP／Worker | 14/14 通過，真 PostgreSQL 17、合成 provider ＋ in-memory storage；未替代真 MinIO 聯合測試 |
| 隊伍查詢／唯讀管理 | 真實 PG：隊伍、角色及既有 roster 匯入關聯及路由共 22/22 通過，空名單額外驗證；無隊伍創建／刪除／成員改寫接口；此為 0012 前一版證據，見後續 0013 真實驗收 |
| 自包含 API 回歸 | 580 pass、144 skip、1 deselected、4 subtests；未連實際外部服務的項目不計為通過 |
| Render HTTP ingress | 真實 llvmpipe CPU Render，兩件 GLB、PNG、byte/SHA、錯誤/重複資料，1/1 通過 |
| API 契約 | Image 14 POST、Text 9 POST、Render 12 POST + 私有探針、Platform 22 POST + 2 私有 GET；Surface Cut 公開 API 另列。前端聯合 6 A + 37 C 一致 |
| 舊期相容測試 | 24 個歷史 phase-one 測試呼叫已退出 canonical bootstrap 的 /internal/demo 或 /internal/urdf，在實際 Render 收 404；沒有恢復舊私有 alias，不能計入現行版本通過 |
| 實際完整 Release CI | caff4b81b227358150cf1d290edecae7012fb50b：真 PostgreSQL + 官方 MinIO + 實際 CPU Render Docker，495 passed / 0 failed / 0 skipped（217.11s）；獨立 Compose/auth/provider 30 passed（8.02s），三容器均無 OOM。見下方 Actions。 |
| 尚未完成 | 公司正式 SSO、正式生成上游、企業 PG/MinIO、Ingress/TLS/IAM、K8s 容量與正式 OAuth2 環境資格；本次 CI 使用隔離合成 provider，不等於公司上線驗收。 |

最新公共 prefix 是 /api/workbench/v1/；私有 callback /api/workbench/v1/internal/job-callback。正式 Web 預設專用 host 根路徑 /，只提供靜態頁面；未知 /api/* 404，不走 SPA fallback。

先前實際 GitHub CI（acaa7438）真實 PG＋MinIO＋Render 整合 493 通過、1 失敗（維運文件舊 schema SQL，而非業務流程失敗）；已修正文件查詢並在最新後端程式 caff4b81 的完整 Release CI 495/495 通過。

完整驗收 Actions：[52097308356](https://github.com/CurrentTi1024/secure-3d-render-api/actions/runs/52097308356)。Frontend pin 0f73f5fb73b58d0f3d79ce7ffffe761bd043b76f，Render pin 91429569d1bd374fd0b89debb48b5a9bdae18be7。此為測試過的確切 commit，不將之後純前端視覺調整聲稱為已驗收。

後續私有探針變更：Workbench/Render GET /health/live、/health/ready，Worker exec 心跳；真實 PG＋HTTP＋worker＋38-route targeted gate 26 passed、1 skipped，合成 producer 8/8，K8s YAML 與跨倉 6 A+37 C 通過；舊 POST readiness 移除。探針提交 a7db1f09ea06de5de82e8fe9ee2a404625de3c21 的真實 PG＋MinIO＋CPU Render 完整遠端 CI [52099517554](https://github.com/CurrentTi1024/secure-3d-render-api/actions/runs/52099517554) 成功，500/500 無跳過，183.99s；Compose/provider 30/30。

0013 單表名單與 audit：實際隔離 PostgreSQL 17，歷史名單轉換、中文 NT/username、遷移阻斷、非法 JSONB、CAS/audit、角色與唯讀 33/33 通過；生成及 Worker 實際 PG 14/14 通過。自包含測試 586 pass、149 skip、1 deselected、4 subtests（不將未執行外部測試算成功）；Ruff / diff check 通過。全量聯合 CI 待本次提交，Frontend pin 3a7f5eb136d3d459bdb868298d336db0089a0735、Render pin 373dcf1d24e7b049ae5218b7744465405dbd1711。
