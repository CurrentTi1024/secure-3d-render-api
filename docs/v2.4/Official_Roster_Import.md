# Workbench 官方隊伍名單匯入｜0013

## 權限與資料結構

官網 OAuth2 身分只提供經驗證 user_id、NT、姓名、部門 ID、部門名稱。角色由本地 user_roles 決定；一般資格唯一依 workbench.team_workspaces.members 中 exact NT 授權。管理員 role=admin、priority=0/1 可依既有規則顯式選擇任意保留隊伍、忽略唯讀；報名仍限定實際隊伍成員。隊伍沒有 is_active、roster_revision 或 roster_updated_at，read_only 為唯一隊伍操作開關。無資格者沒有任何成員關係。

單表：id UUID、official_team_id、team_name、members JSONB [{nt,username}]、read_only、create_time、update_time、update_nt。NT 隊內唯一且精確比對、跨隊可重複；username 歷史未知可 null，新正式名單應提供真實名稱。create_time/update_nt 歷史未知保持 NULL；update_time 由已知舊 roster_updated_at 回填，不宣稱為未知歷史事件。

## 官方名單格式（離線受控，不提供 HTTP CRUD）

新隊伍範例：

~~~json
[
  {"teamId":"TEAM001","teamName":"Example Team","members":[{"nt":"EXAMPLE001","username":"Example Member"}]}
]
~~~

既有隊伍實際變更須由部署者審閱並提供原 updateTime 字串作 expectedUpdateTime（精確 UTC，避免舊匯出默默覆寫新狀態）。相同內容重放不寫入。既有舊格式 memberNt[] 仍可初次匯入/完全相同重放；舊 revision 不儲存、不作授權；isActive=false 舊列拒絕，需人工備份與資格核對，防止將歷史無資格者授權。NT-only 舊輸入不擦除已知 username。

teamId ASCII 1–128 且非保留 robot_library；teamName trim 1–256 可列印；每隊最多1000 unique NT（1–128精確原文），正式 members username 1–256 可列印。上限 2 MiB、一份 1–1000 隊，未知/重複欄位、非法型別或 Unicode 拒絕。未列隊伍保持原狀；不自動刪除或停用。

~~~sh
python -m workshop_api.roster_sync --file /run/roster.json --expect-count 75
python -m workshop_api.roster_sync --file /run/roster.json --expect-count 75 --apply --operator-nt APPROVED_OPERATOR_NT
~~~

Dry-run 不改 DB；apply 必須提供實際授權操作人 NT（--operator-nt 或部署環境 WORKBENCH_ROSTER_OPERATOR_NT），重新核對 update_time，依 teamId 同交易處理完整檔案。所有衝突原子回滾。任何新成員名單或名稱變更僅由可信 operator 匯入，既有 readonly 保留，成功只修改對應資料及 audit。禁止提交實際名單至 Git；CLI 僅顯示統計。站台角色以 verified SSO + user_roles 授權，username 只顯示。

0013 會安全拒絕舊 is_active=false 且仍有成員或未完成工作的資料；不得在未確認實際資格、備份和排空後自動清空。現行管理頁僅 team/list、team/set-readonly，使用 updateTime + expectedReadOnly CAS，不改成員/隊伍名稱。
