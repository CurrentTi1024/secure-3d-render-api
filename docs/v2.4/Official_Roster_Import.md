# 官方身分與參賽名單匯入

## 權限邊界

- 官網 Token 由真實部署的 WORKSHOP_IDENTITY_FACTORY 驗證；只需要官方 NT 與已驗證 Admin 布林值，姓名為選填顯示資料。不可由使用者 Header、舊 PG Admin 紀錄、部門或 NT 字樣推論 Admin。
- 官方 verifier 回傳 OfficialClaims(nt=..., user_id=..., name=..., department_id=..., department_name=...)，不包含角色/隊伍授權；本地 user_roles 與已匯入名單分別管理。
- PG workbench.team_workspaces 中 is_active 且 member_nt 包含該 NT 的紀錄是唯一成員名單。預設第一個本人所属 active 隊伍（official_team_id ASC COLLATE C，id tie-break），多隊可切換，頁首始終標示目前隊伍。無可用隊伍僅可查 context（空 workspaces、activeWorkspaceId:null、permissions 全 false、libraryAdmin:false），即使 context 帶合法格式的顯式 workspace 選擇，零隊仍回空 context；有 eligible 隊伍但選擇未授權者仍 403。其他 C 路由於 body 解析前拒絕 HTTP200 code=403；前端不顯示工作台、Robot Library 或可直達頁面。
- 無本人隊伍的管理員預設第一個 active 隊伍，亦可指定任一 active 工作區做授權管理/編輯，但只有自己實際加入的隊伍可報名；既有角色撤銷水位與交易內活躍名單再驗證不變。
- POST /api/workbench/v1/access/context 新增 actorName（string 或 null），從已驗證官方姓名取值；不可用於權限判定。保留 actorNt 作為稽核及顯示 fallback。官網可在同源 response header 提供 NT／姓名／使用者 ID／部門做顯示同步；Header 不授權。如 NT 改變，前端清除舊 scope 並重新透過 context 確認官方身份及 PG roster，缺失不抹除目前顯示。配置見 [Platform API](Workshop_Platform_API_v2.4.md)。

## 離線匯入：部署者執行一次

由官方來源匯出經核准的複賽清單，不提供公開 HTTP 匯入接口，不需要從 Token 取得隊伍。以下為匿名範例；正式名單僅以受控檔案傳送，不提交於 Git。

UTF-8 JSON，頂層為陣列，每隊一筆，所有欄位必填：

```json
[
  {
    "teamId": "TEAM001",
    "teamName": "Example Team",
    "revision": 1,
    "memberNt": ["EXAMPLE001", "EXAMPLE002"],
    "isActive": true
  }
]
```

- teamId：官方唯一穩定 ID，ASCII A-Z/a-z/0-9/_/-，1..128；保留 robot_library 不可用。
- teamName：可列印名稱，trim 後 1..256。
- revision：官方逐隊版本（非負 int64）。首次可 1，後續變更必須提高；同版同內容重放無改動、同版異動或較舊版整次拒絕。
- memberNt：官方 NT 原文（可列印、1..128、不可前後空白），每隊最多 1000 個、隊內不可重複。多隊同 NT 合法。
- isActive：必須明確 true/false。檔案未列出的隊伍保持不變；停用須另提供該隊新版本且 false。
- 檔案上限 2 MiB、1..1000 隊；可加 --expect-count 75 驗證完整複賽名單筆數。空匯出、未知欄位、重複欄位/隊伍、非法 Unicode 或錯誤型別拒絕。

部署 API 環境已配置 DATABASE_URL、PG CA（使用既有部署配置），先 dry-run：

```shell
python -m workshop_api.roster_sync --file /run/roster.json --expect-count 75
```

確認輸出的 created/updated/replayed 筆數，再明確提交：

```shell
python -m workshop_api.roster_sync --file /run/roster.json --expect-count 75 --apply
```

Dry-run 不修改 DB；apply 重新驗證資料，依 teamId 順序在同一交易內處理整份檔案。任一隊版本落後、衝突或 DB 錯誤，完整回滾。既有 workspace UUID/資產/Job 不重新建立、不刪除。成功後不需重啟 API，下一次驗證 Token 即使用新名單。

注意：CLI 只是一個受控匯入入口，不自行驗證匯出檔來源；部署者必須先確認官方資料與相符版本。禁止把名單、Token 或角色欄位置入公開資料、Git 或瀏覽器。CLI 僅輸出統計，不列印 NT 名單。既有 WORKSHOP_ROSTER_FACTORY 方式仍可由官方整合層提供可信快照；不需要時直接使用離線檔案模式。

名單資格與唯讀獨立：已參賽但停止建立作品的隊伍維持 isActive=true，經核准以 team_workspaces.read_only=true 保留歷史查看；不要用 isActive=false 代替唯讀。全站與隊伍開關詳見 [部署指南](../../deploy/v2.4/README.md)。
隊伍管理頁僅查詢及更新 read_only；不提供新增或刪除隊伍、修改名稱或成員。read_only 更新不改官方 roster_revision 或 roster_updated_at，既有官方名單匯入流程保持不變。
