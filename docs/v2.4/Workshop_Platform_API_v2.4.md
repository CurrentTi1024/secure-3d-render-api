# Robotic 3D Workbench V2.4 — 內部 API

唯一現行 Workbench 契約：同名 [OpenAPI](Workshop_Platform_API_v2.4.openapi.json)。[8 AP 架構](Workbench_8AP_Architecture.md)，[10 表 123 欄完整 PG 字典](Workbench_PG_Schema.md)，[ERD](Workbench_PG_ERD.png)，[0014 遷移門檻](Workbench_PG_0014_Migration.md)。同事 Image2CAD／Text2CAD API 定義不修改；歷史外部文件內的 Workbench 示例以本稿為準。

- 業務 POST /api/workbench/v1/{feature}/{function}；僅私網探針 GET /health/live、/health/ready。Bearer 由官網權威驗證，X-Team-Id 為官方原始 ID，X-Expected-Team-Id 防止 scope 競態。Admin 跨隊需明確選擇；role="admin" 為管理員角色名稱；priority=0 超級管理員、1 普通管理員；無角色記錄的普通使用者 role/priority 均為 null。正式報名作品凍結，不代報名。業務錯誤 HTTP200 code/message/data，HTTP 錯誤由 transport 層處理。
- Image/Video FE 直連分割服務；按生成才上傳媒體及選區。Text job/text-create 支援兩互斥形態：{conversationId,requestId,name,messages,locale?} 無狀態品質檢查，奇數交替訊息且結尾 user，≤129 項、合計≤32000 字；返回 {stage:question|confirm|passed,passed,feedback:string}。{requestId,name,prompt,options?:{format:urdf|glb},locale?} 最終提交。前端保存對話，不落庫；品質檢查產品引導，不是安全授權。
- 內部執行六態 queued/dispatching/running/verifying/succeeded/failed；公開 phase 派生 uploading/upload_failed/queued/running/pending_review/saved/discarded/failed。list summary/total/items、detail 提供 executionState（可 null）、paused、updatedBy、實際可用六或七視角；無 progress/expiry。Worker 採 callback_v24，私網 X-API-Key，外部回調 wire field 不改。Busy 同 attempt 新 dispatch，已授權未知結果保持 permit，人工 retry 同 Job 新 attempt。
- asset/delete、library/delete 為邏輯刪除：不清理已保存檔案，不移除關聯，不改 state/status；一般使用者不可直接 ID 繞過。Admin includeDeleted 可查詢、預覽、收集。asset/download {assetId,source,expectedRevision} 驗權、驗完整性、再次檢查 revision 與 manifest 後回 application/zip；不向普通使用者暴露模型原檔或 MinIO key。PNG binary 同樣按 Content-Type 解析。
- editor/frame 的 viewport 為 [width,height]，實際 CSS 畫布等比例限制至 700,000 raster pixels（每軸64..1600，省略維持1000×700）；API 原樣傳 Render，frame/pick/measure 一致重放相機和 viewport。詳見 Render 契約；七視角與裁切投影維持固定尺寸。
- 保存 candidate keys + revision CAS + 原子 pointer swap；僅無參照退休檔可清理。Cut preview 無 PG 草稿，簽章 receipt 綁 scope/asset/revision，apply 再次驗證；取消不需持久 API。
- Config value typed scalar，global_read_only boolean；config/runtime 更新 expectedUpdatedAt，runtime 只調 maxActive、workerMaxActive、admissionOpen；role/list 與 role/create 回傳 role="admin" 加 priority；role/delete expectedCreatedAt；team/set-readonly teamId+expectedUpdatedAt+expectedReadOnly。統一 createdAt/updatedAt/updatedBy。

## 路由清單

完整 request/response 型別位於 OpenAPI，不另造第二份 schema。

| 路徑 | 方法 | 認證 |
|---|---|---|
| `/api/workbench/v1/access/context` | POST | Bearer |
| `/api/workbench/v1/config/query` | POST | Bearer |
| `/api/workbench/v1/config/upsert` | POST | Bearer |
| `/api/workbench/v1/config/delete` | POST | Bearer |
| `/api/workbench/v1/runtime/query` | POST | Bearer |
| `/api/workbench/v1/runtime/update` | POST | Bearer |
| `/api/workbench/v1/asset/list` | POST | Bearer |
| `/api/workbench/v1/asset/detail` | POST | Bearer |
| `/api/workbench/v1/asset/preview` | POST | Bearer |
| `/api/workbench/v1/asset/import` | POST | Bearer |
| `/api/workbench/v1/asset/rename` | POST | Bearer |
| `/api/workbench/v1/asset/delete` | POST | Bearer |
| `/api/workbench/v1/library/upload` | POST | Bearer |
| `/api/workbench/v1/library/reference` | POST | Bearer |
| `/api/workbench/v1/library/visibility` | POST | Bearer |
| `/api/workbench/v1/library/update` | POST | Bearer |
| `/api/workbench/v1/library/delete` | POST | Bearer |
| `/api/workbench/v1/role/list` | POST | Bearer |
| `/api/workbench/v1/role/create` | POST | Bearer |
| `/api/workbench/v1/role/delete` | POST | Bearer |
| `/api/workbench/v1/team/list` | POST | Bearer |
| `/api/workbench/v1/team/set-readonly` | POST | Bearer |
| `/health/live` | GET | 私網探針 |
| `/health/ready` | GET | 私網探針 |
| `/api/workbench/v1/job/create` | POST | Bearer |
| `/api/workbench/v1/job/list` | POST | Bearer |
| `/api/workbench/v1/job/detail` | POST | Bearer |
| `/api/workbench/v1/job/retry` | POST | Bearer |
| `/api/workbench/v1/job/preview` | POST | Bearer |
| `/api/workbench/v1/job/decide` | POST | Bearer |
| `/api/workbench/v1/internal/job-callback` | POST | 私網 key |
| `/api/workbench/v1/editor/open` | POST | Bearer |
| `/api/workbench/v1/editor/frame` | POST | Bearer |
| `/api/workbench/v1/editor/save` | POST | Bearer |
| `/api/workbench/v1/editor/surface-cut-capability` | POST | Bearer |
| `/api/workbench/v1/editor/surface-cut-preview` | POST | Bearer |
| `/api/workbench/v1/editor/surface-cut-apply` | POST | Bearer |
| `/api/workbench/v1/editor/surface-cut-source` | POST | Bearer |
| `/api/workbench/v1/asset/download` | POST | Bearer |
| `/api/workbench/v1/job/text-create` | POST | Bearer |

正式外部服務、公司 SSO、網路與 K8s 資源仍須獨立驗收。
