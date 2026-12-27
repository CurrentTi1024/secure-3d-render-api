# Robotic 3D Workbench · 2026-12-27 日期分支驗收

此為最新日期功能分支的證據，不是正式上線證明。主分支未合併。

| 範圍 | 實際結果 |
|---|---|
| PostgreSQL / local RBAC | 真實隔離 PostgreSQL 17、migration cutover、角色 API、新舊角色授權世代、並發與唯讀；最新短 prefix 核心回歸 192/192 通過 |
| 真實 PG 生成 HTTP／Worker | 14/14 通過，真 PostgreSQL 17、合成 provider ＋ in-memory storage；未替代真 MinIO 聯合測試 |
| 隊伍查詢／唯讀管理 | 真實 PG：隊伍、角色及既有 roster 匯入關聯及路由共 22/22 通過，空名單額外驗證；無隊伍創建／刪除／成員改寫接口；官方 revision 及時間保持不變 |
| 自包含 API 回歸 | 580 pass、144 skip、1 deselected、4 subtests；未連實際外部服務的項目不計為通過 |
| Render HTTP ingress | 真實 llvmpipe CPU Render，兩件 GLB、PNG、byte/SHA、錯誤/重複資料，1/1 通過 |
| API 契約 | Image 14 POST、Text 9 POST、Render 12 POST + 私有 GET /health、Platform 23 POST；Surface Cut 公開 API 另列。前端聯合 6 A + 37 C 一致 一致 |
| 舊期相容測試 | 24 個歷史 phase-one 測試呼叫已退出 canonical bootstrap 的 /internal/demo 或 /internal/urdf，在實際 Render 收 404；沒有恢復舊私有 alias，不能計入現行版本通過 |
| 尚未完成 | 實際 PG+MinIO+Render 的完整聯合場景需 genuine MinIO server，本次隔離雲端沒有可用 MinIO server/Docker；完整 CI release gate 保留，不容許必要測試 skip；公司 SSO/MinIO/PG 上線資格另行驗收 |

最新公共 prefix 是 /api/workbench/v1/；私有 callback /api/workbench/v1/internal/job-callback。正式 Web 預設專用 host 根路徑 /，只提供靜態頁面；未知 /api/* 404，不走 SPA fallback。

先前實際 GitHub CI（acaa7438）真實 PG＋MinIO＋Render 整合 493 通過、1 失敗（維運文件舊 schema SQL，而非業務流程失敗）；已修正文件查詢，最新 commit 全量 CI 待確認。
