# Workshop Platform API 开发接口规范 · V2.4
2026-12-24 ｜ HTTP API v1 ｜ 第四阶段平台剩余接口契约候选（待正式审查）

**范围：** Image2CAD、Text2CAD、Render 私网与编辑器 open/frame/save 已在前三份独立文档定义。本文件补足平台身份/队伍、配置字典、运行配额、资产与 Robot Library、导入/存储预览、参赛衔接及内部就绪。共18个公开认证 POST 和1个仅内部 POST 探针，不新增公共 GET、GLB/URDF下载、Admin代报名。官网真实身份/报名接口仍由官网团队负责，而非杜撰路径。

## 0. V2.3 → V2.4 变更总览

| 功能 | 现有生产基线 | 本契约目标 |
|---|---|---|
| 身份/队伍 | 官网 Token resolver + PG roster + admin复查 | 保留真实角色、fail-closed与显式跨队编辑，禁止代报名 |
| common config | vendor/category & admin generic config | 统一分页、受控可公开字段、可安全禁用且历史引用不丢失 |
| 运行配置 | global/image_video/text 三行独立 | 两来源 callback+legacy门槛、统一全域/SOURCE窗口、独立Text总量；严禁超发 |
| 模型 | protected PG+MinIO、软删除与版本覆盖 | schema/路由完整、真实6/7可用图、不返回模型/raw key，source pin与最终权限/版本一致 |
| Robot Library | admin上传为unlisted，显式visibility published | 同一工作台默认实际用户/管理员角色，管理员可检索/检视暂未发布素材后验证再公开；普通用户永远不可见 |
| 官网衔接 | 原团队身份/报名由官网管理 | 前端仅传选定授权assetId/revision到官网约定入口，实际报名须团队成员本人，后端官网重新授权；不新增本项目报名服务 |

设计原则：最小必要设计，生产级可靠性。所有字段与动作以当前真实实现及经审查的必要修正为依据，已完成的三份接口不复制。

## 1. 模块职责与公共规范
### 1.1 模块定位
Workshop Web 使用18语言界面及默认台式繁中，业务步骤指向工作台、生成/任务、模型库、编辑器、报名衔接。平台API持久化团队资源和Admin目录，调取同一PG真状态与授权MinIO内容，所有模型二进制只留服务端。以官方team ID对应workspace UUID为权限边界，不加event namespace。注册身份不是平台对象状态；公开报名接口由官网架构提供。

### 1.2 HTTP、路径与身份
公开所有 `POST /api/v1/{feature}/{function}`，请求参数在body；只有运维私网POST /api/v1/system/ready 不走浏览器授权，Render私网GET /health 已见第三份文档。API网关路由采用明确白名单而非/job/* or /api/v1/*，绝不暴露 generation provider B/D、Render、PG/MinIO、内部探针。HTTPS，same-origin / CSRF/私网边界按正式部署验收，不信任用户自报角色/队伍、任意转发header。
公开C接口 `Authorization: Bearer <official token>` exactly once，token有限可见ASCII无任何控制字符/DEL/空格，`X-Workspace-Id` optional canonical UUID（不是官方team ID、不是可信角色声明），选定scope需实际有效；header仅 canonical lowercase UUID（`str(UUID(x))==x`且非nil）；重复/非法header拒绝403，未授权ID禁止fallback。官网官方token经注入 `WORKSHOP_IDENTITY_FACTORY` 验证，真实 actorNt、可选 actorName 与 isAdmin；认证服务不需要提供 team IDs 或默认队伍。以 NT 查询 PG 已匯入且 active 的官方名單，預設第一個本人所属 active 隊伍（official_team_id ASC COLLATE C，id tie-break），多隊仍可切換；無本人隊伍的 Admin 預設第一個可讀 active 隊伍，只能讀取（permissions.canEdit=false）；跨隊寫入必須先經下拉選單顯式選定該 workspace（X-Workspace-Id），同時符合當前 grant fence 與唯讀政策。預設本人隊伍可依原權限寫入。顯式授權 workspace 優先。沒有任何可用隊伍時 context 回空 workspaces、activeWorkspaceId:null、permissions 全 false、libraryAdmin:false；即使 context 帶合法格式的顯式 workspace 選擇，零隊仍回此空 context，不洩露隊伍；有 eligible 隊伍但選擇未授權者仍 403。其他 C 路由於解析請求 body 前拒絕（HTTP200 code=403），前端不呈現工具、Robot Library 或可直達功能。頂部持續顯示目前隊伍；本人實際隊伍成員方可 submit registration。角色观察表仅负向撤销guard，不能把PG旧admin记录当成身份授权；所有写事务/长I/O后fresh token + 同actor/workspace及PG recheck，正式SSO未提供时fail-closed，禁止demo身份生产开启。

公開瀏覽器 C 與官網 Bearer 契約保持不變；私網 Image2CAD、Text2CAD、Render 的伺服器間 X-API-Key 認證見各自 API 文檔，不可由瀏覽器攜帶、配置或接收。唯一公開 A-only ImageCAD browser key 不屬於私網憑據，OAuth2 Proxy 登入後直接路由至 Image2CAD；見 Image2CAD 契約。官網 gate 與工作區授權不可被內部密鑰替代。

前端統一使用同源 Cookie，OAuth2 Proxy 驗證登入後向 C 路由注入官方 Bearer。瀏覽器不設定 Authorization，也沒有手動 token 登入。API 仍驗證唯一官方 Bearer，不接受自報身份／角色 Header。

### 1.2.1 官網 Response Header 身份顯示同步

OAuth2 Proxy 是唯一瀏覽器登入入口，同源 Cookie 由 Proxy 驗證；C 路由所需 Bearer 僅由 Proxy 注入 API。前端統一 Axios response interceptor 只讀取已配置的顯示欄位，名稱大小寫不敏感、值需通過基本格式與安全檢查。不保存 token，也不從 response 讀取或傳回 Authorization。

| 顯示欄位 | 獨立 Web 環境變數 | 預設 response header（待公司實際名稱確認） |
|---|---|---|
| NT | WORKSHOP_USER_NT_HEADER | X-User-NT |
| 姓名 | WORKSHOP_USER_NAME_HEADER | X-User-Name |
| 使用者 ID | WORKSHOP_USER_ID_HEADER | X-User-ID |
| 部門 | WORKSHOP_USER_DEPARTMENT_HEADER | X-User-Department |

部署將這四個 header 名稱寫入公開 runtime `window.workshopDeployment.identityHeaders={nt,name,id,department}`；只配置名稱，不配置使用者資訊或秘密。相同 NT（忽略大小寫）的有效非空 response 值更新目前顯示；缺失欄位保留既有值。資料只存在記憶體。若 NT 改變或不符合已驗證 actorNt，立即取消舊工作區請求與結果、重新載入並重新呼叫 /api/v1/access/context，由正式 Bearer 驗證 actorNt 及 PG roster 重新判定；身份未確認前不套用舊隊伍權限或其他使用者欄位。顯示 header 永不授予身份、Admin 或隊伍權限，actorName 仍可為 null。

公司 OAuth2 Proxy 不需因此修改；先以實際同源 API response 確認名稱與可讀性。若部署現有標準 X-Auth-Request-User 確為 NT，可按實況將 NT 映射為該名稱。官方 OAuth2 Proxy 7.14 支援 [set-xauthrequest](https://oauth2-proxy.github.io/oauth2-proxy/7.14.x/configuration/overview/#header-options) 及 [injectResponseHeaders](https://oauth2-proxy.github.io/oauth2-proxy/7.14.x/configuration/alpha-config/#how-to-inject-custom-headers)；兩者屬不同配置模式，不混用；不應開啟向瀏覽器回傳 access token 或 Authorization 的選項。所需欄位必須確實位於瀏覽器可見的同源 response，而非只出現在上游 request；不為此引入 CORS 或新的身份查詢 API。未確認的公司欄位名稱保留為部署變數。隔離 OAuth2 Proxy + Dex 實機探測：成功 context response 的 X-Auth-Request-User 為 Dex opaque subject，不等於 actorNt；X-Auth-Request-Email 存在，Preferred-Username、Groups 與 Authorization response header 不存在。這證明應先確認 claim 語義，不可盲目將標準 User header 當 NT；此為本機 fixture 探測，非公司設定證據。
### 1.2.2 參賽隊伍與全站唯讀

唯一有效規則：有效唯讀 = 全站唯讀 OR 隊伍唯讀（PG 布林值，預設 false）。不新增競賽階段、截止日期或狀態表；官網獨立決定參賽提交時間。已取得資格但淘汰的隊伍保留 active，必要時設定 read_only=true，原有結果仍可閱讀；從未取得資格仍進入獨立「目前無參賽資格」頁。

- context 回傳有效 readOnly，每個 WorkspaceOption 也回傳其有效 readOnly。唯讀隊伍 canRead=true；canEdit=false、canSubmitRegistration=false（管理員亦不可越過）。注意 readOnly 只代表全站或隊伍凍結，與 Admin 尚未顯式選擇外隊時的 canEdit=false 不同；可寫外隊不因預設只讀而標為凍結。全站唯讀另關閉 libraryAdmin 與共享管理寫入。
- 前端持續顯示目前隊伍及「唯讀模式」；左下角隊伍列為簡潔的下拉選單，目前隊伍綠色勾選，隊伍多時可搜尋及捲動；管理員標記緊鄰使用者名稱，不在選單重複個人資料。可查看工作台歷史、我的模型／組裝、七視角、任務中心及 Robot Library；隱藏生成、匯入、編輯、儲存、刪除與參賽提交等純寫入入口。強制直達寫入頁改走相應讀取頁。
- 後端在各使用者寫入及最終交易核驗 PG 唯讀狀態，拒絕 HTTP 200 code=403。全站唯讀亦禁止公共設定管理與 Robot Library 寫入等共享 Admin 操作；保留身份與 roster、PG 權限驗證。已儲存七視角（asset/job preview）與歷史讀取維持。即時 3D 編輯器 open/frame/save 屬受保護的編修流程，全部要求目前 permissions.canEdit=true，即使只旋轉或量測；凍結或未顯式選定外隊的 Admin 直接呼叫也回 HTTP200 code=403。裁切 capability 對無編輯權的使用者回 enabled:false，不開啟裁切工作流。平台無報名寫入端點；官網外部參賽提交應獨立遵守 canSubmitRegistration 及自身期限，不可僅依畫面隱藏。
- 主動凍結只暫停尚未 admission 的 queued generation；已有 admission 的執行、內部回呼、核驗及對帳仍安全完成，解除後照常處理 queue。不刪除資料、不取消已執行任務。
- 公司 OAuth2 Proxy 的六個 A 直接 Image2CAD 路由仍只經登入及公開專用 key，不查 Workshop PG，不可能藉此建立或保存新生成 Job；C 才是持久化寫入權威。唯讀前端不進入 A 操作頁。
- 全站設定存在 common_configs 保留組 workshop_policy、key read_only、value_json={"readOnly":false}；不得透過通用公開配置查詢或修改。隊伍開關為 team_workspaces.read_only。受控操作見 [部署指南](../../deploy/v2.4/README.md)。
### 1.3 数据、幂等、序列化
JSON UTF-8 lowerCamelCase，拒绝重复key、未知字段、非有限数、非法surrogate；语法损坏400，合法字段不符业务422。所有新 mutation 带 canonical UUIDv4（旧已保存幂等记录的normalized UUID回放先按现有receipt核对，不强制重新生成旧ID）和适用expectedRevision 0..2^53−1。规范指纹包括实际actor、操作、workspace/目标资源、规范正文；相同资源范围已持久key/指纹回原结果（config/runtime/asset mutation是目标资源级最新receipt；不同资源相同UUID可以独立执行，但绝不能借用别的成功结果；creation ID实际按scope/actor/requestId确定，不假称全局UUID去重），跨actor/目标/不同指纹不可借用，过时revision409；同一资源仅记录最近一次mutation receipt时，更早request重放不能保证返回历史快照，应明确 stale409并刷新，禁止伪造长期日志。新建upload由 deterministic stable ID和creation receipt追踪；未确认提交不换新ID。现有 `asset_write_ops` 负责编辑覆盖（见第三份契约），PG row locks按固定顺序，object候选先校验再原子publish，不能用新stamp改变既定数据。
分页默认page1/pageSize9，page∈[1,100000]，pageSize∈{9,18,36}；keyword trim ≤128，literal case-insensitive，不作为SQL模式表达式，total、items、facets同一个一致性snapshot；顺序稳定（更新时间/id或配置group/key/id），不传全量爬取目录。
名称：用户省略系统前缀，API添加 SINGLE-/ASSEMBLY-；平台当前元数据NFKC trim且禁止路径/控制字符、组别名规范化比较；生成接口NFC是已冻结契约，其独立输入仍按对应文档。返还名称必须以实际资产名为准，禁止前端重复前缀；统一工作区唯一性比较使用既有NFKC+空白归并+casefold，不偷偷改历史存储displayName。

### 1.4 Envelope、HTTP 与二进制
成功 `{"code":0,"message":"Success","data":{...}}`；失败业务HTTP200 code!=0 英文 message,data:null；Axios response interceptor HTTP error→error，HTTP200非0→warning。真正HTTP400/401/413/415/429/500/502/503/504处置transport；业务403/404/409/410/422/503按现有api边界。仅 `asset/preview` 成功原始 image/png，Cache-Control private,no-store/nosniff，错误JSON，前端按Content-Type分流。生成 `job/preview` 已在第一/二文档。严禁raw GLB/URDF、MinIO list/presigned模型 URL、真实存储secret给浏览器。所有输出含授权metadata，无数据库/对象存储错误栈。

### 1.5 资源与边界
导入有效文件 GLB、扩展URDF（单文件无依赖时）、ZIP、完整未加密7z，各≤32MiB，检查真实文件magic、URDF包依赖/解包预算和实际 mesh/纹理；文件名及扩展不作为格式权威。前端上传实际bytes SHA256，API再算原bytes、总body/spool/在途local slot有界。每次恰好一 file part和声明的各单值字段；拒绝重复/未知字段、重复part/Content-Disposition/Content-Type、非法UTF-8/控制符和boundary/trailing data。采用实际底层严格解析而非FastAPI最后值覆盖；authenticated upload具单调总receive deadline、声明总长度和实际累计上限，取消/超时时真实spool/输入permission清理；不让慢请求占住无限资源。测试两个上传routes duplicate SHA/name/file、slow body与disconnect，保留Image/Video既有独立规范。照片视频和 Text 已独立定义。业务运行配置不限组织固定4 Pods，实际 source/global caps见两生成文档；管理员调整不得释放未明确停止的授权执行。
### 1.6 身份与部署验收
官方claims timeout等不能复用过期权限。实际 adapter 默认验证5s/排队1s/max_inflight32，任务真实结束才释放，禁止伪造Admin。正式网关TLS、SSO配置、验证多队/离队、Admin role revoke及并发取消、真实team roster同步、MinIO IAM均为外部验收；不声称本机mock就是公司上游。运行开关默认receipt_v23，迁移需各source drain；适用Render七图/严格版开关按第三份文档，不静默切换旧部署。

## 2. 核心链路、数据及状态
### 2.1 授权及资产操作
```mermaid
sequenceDiagram
 participant B as Browser
 participant A as Workshop API
 participant S as Official SSO
 participant P as PostgreSQL
 participant M as MinIO
 participant R as Render private
 B->>A: POST access/context with Bearer
 A->>S: verified NT/name/admin
 S-->>A: claims
 A->>P: active roster and role guard
 A-->>B: allowed workspace context
 B->>A: POST asset/import (file + name+kind+SHA)
 A->>P: authorized creation claim
 A->>R: private validate & 6/7 previews
 A->>M: candidate complete objects
 A->>S: fresh authorization
 A->>P: transaction verify claim & publish saved
 A-->>B: id/revision
 B->>A: POST asset/preview (assetId/revision/view)
 A->>P: authorized descriptor
 A->>M: exact read length/SHA/mime check
 A->>S: fresh identity
 A->>P: current revision/manifest
 A-->>B: protected PNG only
```

### 2.2 PG/MinIO 与资产来源
沿用9张domain表（`common_configs,job_runtime_config,team_workspaces,generation_jobs,job_execute_log,assets,robot_library_assets,asset_write_ops,workspace_role_grants`）；PG字段与实际 migration 0002 v23→0006回调来源扩展，workspace_id FK team_workspaces。Robot Library不依赖普通队伍拥有者，Admin单独管理，共享只读。团队资产来源AI生成、user导入、assembly；明确输入关节/尺寸/来源。存储对象key由PG分配在配置的私有bucket，模型和正交/iso图片manifest真实字节hash/size/type，候选/原保留/依赖指针均服务端有权访问，客户端只拿asset id/revision。不根据用户name拼任意路径/中文folder，不新增event namespace。现有实际 import作为 assembly 时以一个原生源依赖+assembly_json表示，不能假装一个文件内每个mesh是可独立拆解的多物体编辑；用户如需多部件需分别导入或在编辑器加入多个实际source。GLB格式不表示单体/组装类型，用户分类由kind选项决定。
### 2.3 状态
```mermaid
stateDiagram-v2
 [*] --> creating
 creating --> saved: verified team import
 creating --> unlisted: verified admin upload
 creating --> failed: confirmed invalid/failure
 unlisted --> published: admin verifies all objects
 published --> unlisted: admin visibility false
 saved --> saved: atomic overwrite revision+1
 saved --> deleted: soft delete no current access
```
生成job仍按前两篇状态机，资产审核后才 saved。Library upload默认unlisted，不因上传成功立即公开。后续管理员通过明确publish/visibility；普通用户不能读未发布id、thumbnail、manifest或间接存在信号。已保存的组装自身合法pin独立，源软删/库隐藏不强删原bytes；普通目录与新选择只显示当前允许模型。
### 2.4 运行配置与报名
`runtime/query/update` 管global/Image/Text的分发阈值、协议、gate；render同步请求资源由独立配置管理，不放入job表。只有Admin能修改，事务global→scope；gate关闭新建重试但允许旧队列排空，当前授权不回收，协议切换须来源cap=0且无活跃/queued/verify、真实兼容service准备，rate历史保留。Image legacy/callback及Text共用PG全局计数；callback Text无worker长期业务cap，实际供应商API-key并发由provider负责。Admin不能绕过真实stop而通过配置伪造release。
报名衔接目前是官网提供受控 event/team context 并重新授权。平台只能返回本人允许的team模型选择与 `permissions.canSubmitRegistration`，已导出/已发布状态来自权威官网/PG published_ref。**没有平台报名提交API。** 前端挑选参赛/跳转需走实际官网约定路由（外部契约未提供），只提交id/revision，不给MinIO原始文件URL，不以Admin代团队报名。若官网需锁定published_ref，应由后续正式官网接口契约/权限及原子事务验收，不能伪造本repo已实现。

## 3. Workshop Backend：18 个公开POST + 1 个内部探针
| 模块 | 路径（/api/v1 前缀） | 权限 |
|---|---|---|
| Access | POST /access/context | 已验证官网身份，允许无活动workspace |
| Common Config | POST /config/query | 通用用户仅vendor/category活跃；Admin可查非公开配置 |
| Common Config | POST /config/upsert | Admin |
| Common Config | POST /config/delete | Admin |
| Runtime | POST /runtime/query | Admin |
| Runtime | POST /runtime/update | Admin |
| Asset | POST /asset/list | workspace读权限或公开库 |
| Asset | POST /asset/detail | 授权workspace或已发布library；Admin显式未发布预览 |
| Asset | POST /asset/preview | 同detail，绑定revision；raw PNG |
| Asset | POST /asset/import | workspace写权限 |
| Asset | POST /asset/rename | workspace写权限，非published/locked |
| Asset | POST /asset/delete | workspace写权限，软删且非published |
| Robot Library | POST /library/upload | Admin |
| Robot Library | POST /library/reference | Admin |
| Robot Library | POST /library/visibility | Admin |
| Robot Library | POST /library/update | Admin；共享目錄可寫 |
| Robot Library | POST /library/delete | Admin；共享目錄可寫 |
| Robot Library | POST /library/replace | Admin；共享目錄可寫，multipart |
| Ops | POST /system/ready | 私网内部probe；不可浏览器 |

所有以下示例中的UUID及名称仅结构示例，非真实参赛者资料。
### 3.1 POST `/api/v1/access/context` — 获取当前权限及队伍
请求JSON `{}`（拒绝额外参数）。已验证bearer，workspace非必选。返回：actorNt string,actorName string|null,isAdmin bool,workspaces WorkspaceOption[],activeWorkspaceId UUID|null,permissions Permission,libraryAdmin bool,readOnly bool。WorkspaceOption{id,teamName,readOnly,role:{canRead,canEdit,canSubmitRegistration}}。每個 WorkspaceOption.role.canEdit 代表明確選定後可用的潛在編輯權限，不等於本次 context.permissions.canEdit；無本人隊伍 Admin 的隱式預設外隊，若未凍結可有 readOnly=false、option.role.canEdit=true，但 context.permissions.canEdit=false，選定同一隊伍以顯式 header 重新取得 context 後才可編輯。角色来自已驗證官方身分；workspace 成員關係僅來自 PG 已匯入名單，actorName 為展示用且可為 null。預設第一個本人符合資格的 active 隊伍（排序 official_team_id ASC COLLATE C, id），Admin 無本人隊伍則預設第一個可讀 active 隊伍（permissions.canEdit=false）；需顯式選定 workspace 並通過 grant fence 與唯讀政策才可跨隊寫入；本人隊伍預設可依原權限寫入；顯式授權 workspace 優先，預期 workspace header 綁定預設結果，變更回 409。無資格回空隊伍、activeWorkspaceId:null、permissions 全 false、libraryAdmin:false，其他 C 端點於 body 解析前回業務 403。詳見 Official_Roster_Import.md。
```json
{"code":0,"message":"Success","data":{"actorNt":"NT001","actorName":"Member A","isAdmin":false,"workspaces":[{"id":"d16091e1-d7f9-4a12-b23d-10fe265fdab0","teamName":"Team A","readOnly":false,"role":{"canRead":true,"canEdit":true,"canSubmitRegistration":true}}],"activeWorkspaceId":"d16091e1-d7f9-4a12-b23d-10fe265fdab0","permissions":{"canRead":true,"canEdit":true,"canSubmitRegistration":true},"libraryAdmin":false,"readOnly":false}}
```
空权限无默认workspace时返回空active及全部false，不能在前端伪造默认Admin。401无/无效Token，403非法/越权workspace，503官方验证/PG不可用。

### 3.2 POST `/api/v1/config/query` — 查询通用配置
| 字段 | 类型 | 必填 | 约束 |
|---|---|---|---|
| page,pageSize | int | 否 | 共用Page |
| group | string/null | 否 | /^[a-z][a-z0-9_]{0,63}$/；普通仅vendor/category |
| keyword | string | 否 | ≤128，默认"" |
| includeInactive | bool | 否 | 默认false；仅Admin可true |
请求 `{"group":"vendor","keyword":"Universal","page":1,"pageSize":9}`。成功 data `{items:ConfigItem[],total,page,pageSize}`。普通客户端仅得到 vendor/category 对外安全字段（id/group/key/displayName/value严格投影成 `{displayName}`/revision/active），不要把管理员塞进通用JSON的任意密钥、内部URL、私有配置返回普通用户。Admin查所有groups也禁止把密钥存common config（部署Secret专管），限制value 8KiB且合法JSON。现有响应普通用户直接返回value_json需审查并最小修正安全投影。

### 3.3 POST `/api/v1/config/upsert` — 新增/更新
| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| id | UUID/null | 更新 | 创建省略 |
| group | string | 是 | key 的scope |
| key | string/null | 否 | /^[a-z0-9][a-z0-9_-]{0,127}$/，创建可由displayName规范slug生成；更新不可改 |
| displayName | string | 是 | NFKC/trim并归并空白，1..256 |
| value | JSON object | 否 | 默认{}、≤8KiB，displayName由上层覆盖，不存secret |
| active | bool | 否 | default true |
| expectedRevision | int/null | 更新 | 创建不传 |
| requestId | UUIDv4 | 是 | 幂等 |
请求 `{"group":"vendor","key":"ur","displayName":"Universal Robots","value":{},"active":true,"requestId":"2b4fa203-7c0d-41b5-861a-14e9ba5a7780"}`。成功data ConfigItem{id,group,key,displayName,value,revision,active}。同group key唯一，vendor/category规范display name去重，即使停用也不可重复；更新只能修改value/name/active，不改key或group。Admin身份、group advisory lock+revision+receipt按现有逻辑，真实撤销时fail-closed。已引用库素材的厂商类别停用后保留历史显示和现有发布素材可读，不允许新上传/发布绑定失效配置。

### 3.4 POST `/api/v1/config/delete`
请求 `{id:UUID,expectedRevision:int,requestId:UUIDv4}`。仅Admin，按group锁及revision，软禁用，不删除数据库referenced行或历史库素材。成功 `{"code":0,"message":"Success","data":{"id":"d16091e1-d7f9-4a12-b23d-10fe265fdab0","revision":1,"active":false}}`。普通用户查询不返回inactive，已见当前库需要的历史显示标签仍可通过asset facets投影。不因配置停用强制删除已保存组装。

### 3.5 POST `/api/v1/runtime/query`
JSON `{}`，Admin-only。成功 data.items长度3（global/image_video/text），各为RuntimeItem{scope,revision,...RuntimeSettings}。配置不暴露AI key或真实机器credentials，不提供假并发数据。actual running/queued计数另由job list/metrics权威计算，不由配置maxActive推断。

### 3.6 POST `/api/v1/runtime/update`
| 字段 | 类型 | 必填 |
|---|---|---|
| scope | global/image_video/text | 是 |
| changes | RuntimeSettingsPartial | 是，至少1非null字段 |
| expectedRevision | int | 是 |
| requestId | UUIDv4 | 是 |

```json
{"scope":"text","changes":{"maxActive":3},"expectedRevision":7,"requestId":"2b4fa203-7c0d-41b5-861a-14e9ba5a7780"}
```
成功 data=修改后完整RuntimeItem。锁global后目标scope、receipt幂等+revision、约束cross-fields：2heartbeat<lease，busyBase≤busyMax，executeDeadline<dispatchGrantWindow；source admissionOpen/protocol仅适用image_video/text。已授权名额只由权威实际停止释放，降低cap不杀任务、不强行释放，停止新admission但已有queued可排空；maxActive=0不能在queued/active仍在时切protocol。只有旧与目标均admissionOpen=false且scope maxActive=0、无上传/queued/unfinished/verify，完成可信发布运维外部联调后事务CAS；gate关闭保持正数cap先正常drain，随后归零切换。配置接口不能自行验证同事部署完成；经外部正式release证据后再恢复cap/打开gate，保留rolling历史，Text自身切换不重置Image窗口；window扩大仅按文档保守屏障。禁止用Admin配置endpoint绕过正式上游验证；实际UI显示当前模式/配额和变更风险。运行参数详见5.2和生成文档。

### 3.7 POST `/api/v1/asset/list` — 模型／Robot Library 列表
| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| scope | single/assembly/library/published | 是 | 不混合工作区与共享库；published当前官网已发布只读资产 |
| page,pageSize | integer | 否 | 1..100000；9/18/36 |
| keyword | string | 否 | literal substring≤128 |
| categoryId | UUID/null | 否 | library only |
| vendorIds | UUID[] | 否 | library only，多选≤100，默认[] |
| excludeAssetId | UUID/null | 否 | 在编辑器选择时按实际scope排除当前自己 |
| includeUnlisted | bool | 否 | Admin+scope=library专用（待审查必要修复）；默认false，普通用户传true明确403 |

```json
{"scope":"library","keyword":"gripper","page":1,"pageSize":18,"categoryId":null,"vendorIds":[]}
```
成功 data `{items:AssetSummary[],total,page,pageSize}`。scope=library 额外 `categories,vendors,vendorFacets` 类型 Option{id,slug,displayName}[]。vendorFacets根据category+keyword+exclude及可读发布状态统计、独立于已选vendor与当前页；前端切类别后清理不在当前facet中的厂商选择，普通模型分页从PG当前一致snapshot。Admin查看未发布目录是明确筛选选项，不默认混入所有普通用户目录。当前真实实现仅visible && ready，导致Admin刷新无法找回unlisted稿件，本契约用小范围includeUnlisted扩展并同步detail/preview权限，而非增新API；items/total/facets及历史标签的可见性条件必须同一snapshot一致。explicit flag须scope library并当前Admin观察guard，普通用户的默认查询不含unlisted数量/状态/厂商facets，且该flag不可透传editor/source打开。Admin列表能显示有权限的真实metadata，不泄露模型。普通关键词不用于SQL pattern，不返回跨workspace记录。
资产scope=single/assembly均已saved&未软删、未published，scope=published为已发布资产（当前只读，非所有队伍公共排行）。公开共享Robot Library不要求工作区，标准素材用户不可改源尺寸。分页查询总量/facets consistency，以实际数据库状态为准。

### 3.8 POST `/api/v1/asset/detail` — 获取授权元数据
| 字段 | 类型 | 必填 |
|---|---|---|
| assetId | UUID | 是 |
| source | workspace/library | 否，默认workspace |
| includeUnlisted | bool | 否，默认false；Admin显式library专用（待审查） |

成功 AssetDetail=AssetSummary加适用dimensionsMm、baseDimensionsMm（仅可验证时）、links[]、controls[]、jointPreset{}。对Library从实际authorized metadata JSON（私有，≤256KiB、字节SHA）读取安全标量，按rig信息验证后返回，不传文件路径/raw。真实历史无部分维度/关节允许省略而不是假数值。可用views数组只能根据已验证完整manifest为6/7或[]；部分分配/已提交manifest异常在list fail-closed为空（不虚构完整集），detail/preview明确502；缺失未分配iso仍404且不访问MinIO。无效存在的metadata不是“缺省”：真实dimensions有限正向量、rig.link/control名称/唯一性、default/limit及jointPreset已知控制范围、stats一致，异常502；真正不存在字段才省略，禁止透传任意private嵌套结构。用户当前授权与revision在对象读取完成之后再fresh复查。
请求 `{"assetId":"d16091e1-d7f9-4a12-b23d-10fe265fdab0","source":"workspace"}`。失败404not found/deleted/不可见、403workspace scope/非法unlisted、409revision变更、502坏metadata或存储完整性；普通用户不能通过状态码区分其他队伍的存在性。若显式Admin `includeUnlisted=true` 必须 source=library、同交易当前admin observation仍有效；普通用户true→403，默认false维持现有目录。detail/preview长I/O完成后fresh同actor+当前admin role或workspace roster读权限锁复验。

### 3.9 POST `/api/v1/asset/preview` — 受保护单张PNG
| 字段 | 类型 | 必填 |
|---|---|---|
| assetId | UUID | 是 |
| source | workspace/library | 否 |
| expectedRevision | int | 是 0..2^53−1 |
| view | front/back/left/right/top/bottom/iso | 是 |
| thumbnail | bool | 否，默认false |
| includeUnlisted | bool | 否，Admin明确请求 |

```json
{"assetId":"d16091e1-d7f9-4a12-b23d-10fe265fdab0","source":"workspace","expectedRevision":3,"view":"iso","thumbnail":false}
```
HTTP200 raw image/png; private,no-store/nosniff。缩略图最多320×224按等比缩小，full原实际图（新模型512×360单帧完整PNG；历史安全边界按原图约束，不无证据强制改为七视角或假图）。API定位PG实际分配的view key，核对descriptor byte length/SHA/MIME及PNG实际decode；若view在实际preview_keys未分配（例如旧6请求iso），明确404且不访问MinIO；若已分配但desc损坏或bytes不符为502，不伪装视图缺失。未授权不读取MinIO；读图后fresh token+同资产revision及manifest再次核对，变化409。返回错误为JSON envelope，浏览器按类型区分；只发PNG，不发模型包。滚轮放大及6/7组件基于availableViews动态排列。

### 3.10 POST `/api/v1/asset/import` — 上传自己的模型
C、multipart/form-data，准确file part长度/实际sha。字段：
| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| file | binary | 是 | GLB / 扩展URDF / ZIP / 未加密7z ≤32MiB |
| name | string | 是 | 模型后缀≤128，system prefix由kind决定 |
| kind | single/assembly | 是 | 用户选择，不猜测档案是不是多体 |
| requestId | UUIDv4 | 是 | 同一上传重试稳定 |
| mediaSha256 | string | 是 | 64 lowercase hex，实际原始bytes |
示例multipart：file=@arm-description.zip，name=Wafer Transfer Arm, kind=single, requestId=上述UUID，mediaSha256=真实hash非示例字符串。成功 `{"code":0,"message":"Success","data":{"id":"d16091e1-d7f9-4a12-b23d-10fe265fdab0","revision":0}}`。32MiB上限、归档实际magic、依赖验证、Render保存新的7图或兼容flag0，上传/解析/存储失败不发布部分资产。将file导入kind=assembly时以单源的有效assembly.json及独立pin存储，而非把网格猜测成多物体。稳定creation_id受实际workspace+actor+requestId约束；PG候选创建gate/fence/lease，同一内容重复返回原result，改变指纹409；失败原候选按GC清理。用户主体不能把库标为自有模型绕过身份，所有图及metadata真实保存成功才返回业务成功。

### 3.11 POST `/api/v1/asset/rename`
请求 `{assetId:UUID,name:string(suffix≤128),expectedRevision:int,requestId:UUIDv4}`；同workspace写权限，非锁定或已发布。使用当前kind补 SINGLE-/ASSEMBLY- 前缀，规范化检查唯一性及保留名字符号，用户只输入后半段；历史资产不重新生成文件名/MinIO路径。PG recheck workspace+lock_names+target revision，已有asset_write_ops未结束返回409，避免与保存覆盖竞争。结果 `{id,revision}`，相同最近mutation重放返回receipt，旧于当前最近receipt的请求按版本冲突，不无限扩展历史。名称不改变源文件或既有组装实际依赖。

### 3.12 POST `/api/v1/asset/delete`
请求 `{assetId,expectedRevision,requestId}`。同workspace写权限、未published，软删除。事务revision+1，deleted_at/actor记录，在用户目录/新引用/预览不可见；保留DB记录和现有MinIO bytes（不可因软删直接物理删除），已经保存的独立assembly pin继续合法可用。后端有受控GC仅针对无引用的候选和真正已规定生命周期资源，不把普通用户软删除等同物理清除。删除后旧资源详情授权404；已确认相同删除重放可返回既存receipt（不能变为可查看/恢复），其他操作不复活。UI垃圾桶与常用操作分开，confirm文案只“删除”，不对用户展示后端软删/版本管理。
成功 data `{id,revision,deleted:true}` 已按真实代码核对。

### 3.13 POST `/api/v1/library/upload`
**Admin，multipart**
| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| file | binary | 是 | 合法GLB/URDF/ZIP/7z≤32MiB |
| name | string | 是 | ≤256，模型展示名，不介入真实key |
| vendorId/categoryId | UUID | 是 | 共用config active有效，不接受自报名字代替 |
| requestId | UUIDv4 | 是 | 同一次上传稳定 |
| mediaSha256 | string | 是 | 真实源文件SHA256 |
| referenceUrl | string/null | 否 | ≤2048，绝对HTTP/HTTPS URL，无用户名/密码/control/backslash；后端只保存不访问URL |
管理员远程query/新增vendor/category（3.2/3.3），选择已持久ID后再上传。`library/upload`不接受团队workspace资源归属，不向普通用户默认公开。由Render真实解析native档/七图（flag0兼容）、保存原file、metadata JSON及可选衍生GLB（私网），final fresh Admin+启用分类/厂商确认及creation fence提交；返回 `{"id":UUID,"revision":0,"status":"unlisted","ready":true}`。UI需显式发布且可重新进入稿件目录（通过Admin includeUnlisted）。真实未完成/未验证稿件不可发布。标准模型后续用户不能改尺寸，但能选择实例pose和合法native关节。MinIO真实命名/route层级以现有配置和服务端生成ASCII key为准；模型路径/MinIO secret不发给FE，不使用中文显示名做任意path。

### 3.14 POST `/api/v1/library/reference`
Admin，`{assetId,referenceUrl:string|null,expectedRevision,requestId}`；允许修改已验证unlisted或published库模型外部介绍URL，null清空。HTTP/HTTPS绝对URI，无user:password、control/backslash、非法port，最大2048。后端不发fetch/HEAD，外链UI以安全新tab隔离（显示真实domain、rel noopener/noreferrer），防止javascript/data及任意本地路径。事务锁revision及当前合法Admin，结果 `{id,revision,referenceUrl}`。
### 3.15 POST `/api/v1/library/visibility`
Admin，`{assetId,visible:bool,expectedRevision,requestId}`。查看未发布稿件并确认后 publish visible=true：API实际校验所有manifest（原model及6/7预览精确集合和分配键）与extras存储字节/类型/hash，当前启用vendor/category，真实ready；重新验证Admin、同资产manifest/extra/format及revision、vendorId/categoryId未变、实际启用且仍Admin当前观察锁后事务更新；unlist=false仅更改可见状态，不删除底层模型和已保存组装自己的pin；普通用户新查询/新加入拒绝。
成功
```json
{"code":0,"message":"Success","data":{"id":"d16091e1-d7f9-4a12-b23d-10fe265fdab0","revision":1,"visible":true,"status":"published","ready":true}}
```
任何真实PNG/源bytes/关节metadata无效失败502/422；不发“成功发布”而未完整。重复mutation按稳定receipt和权限，不二次发布。

### 3.16 POST `/api/v1/library/update`

僅真實 Admin、全站未唯讀且仍具有效授權；共享 Robot Library 不受當前隊伍唯讀限制（context.libraryAdmin=true）。修改名稱、廠商、分類、參考網址，不修改模型或預覽圖。管理者從獨立編輯 icon 開啟表單，以既有遠端廠商／分類選擇元件填值，儲存／取消；一般使用者不顯示管理入口。

| 欄位 | 型別 | 約束 |
|---|---|---|
| assetId | UUID | 既有未軟刪 ready 目錄資產 |
| expectedRevision | integer | 必須符合目前 revision |
| requestId | UUIDv4 | 單次操作穩定識別 |
| name | string | NFKC 後 trim；1..256 |
| vendorId/categoryId | UUID | 兩個字典項目皆須 active |
| referenceUrl | string/null | HTTP/HTTPS，沿用 reference 驗證；null 清除 |

```json
{"assetId":"d16091e1-d7f9-4a12-b23d-10fe265fdab0","expectedRevision":3,"requestId":"2b4fa203-7c0d-41b5-861a-14e9ba5a7780","name":"Robot A","vendorId":"173e6640-6534-41f2-bd68-ad099652de6d","categoryId":"98ec258e-fdfe-46ba-9e15-73a655140ca0","referenceUrl":"https://vendor.example.invalid/model"}
```

```json
{"code":0,"message":"Success","data":{"id":"d16091e1-d7f9-4a12-b23d-10fe265fdab0","revision":4,"name":"Robot A","vendorId":"173e6640-6534-41f2-bd68-ad099652de6d","categoryId":"98ec258e-fdfe-46ba-9e15-73a655140ca0","referenceUrl":"https://vendor.example.invalid/model"}}
```

同廠商／分類內名稱使用 NFKC＋casefold＋空白合併比較，同名的 staging/ready 未刪項目不得重複（failed 保留款不佔名）；上傳及修改同一名稱以 PG advisory lock 串行核驗。保留原 published／unlisted 狀態，assetId、MinIO 原始上傳 path、model/preview manifest 及既有組裝 pin 不變，即使廠商、分類修改亦不搬動檔案。最後交易重新檢查 Admin grant、全站政策、字典活躍狀態、revision。確切最新 requestId/Fingerprint 重放原 receipt；同一 requestId 不同輸入或 revision 過時回業務 409，刷新目錄再操作。異常參數 422，失授權 403，不存在／已刪 404。

### 3.17 POST `/api/v1/library/delete`

管理者使用獨立垃圾桶 icon，顯示模型名稱及「刪除」確認，取消為安全預設；不向一般使用者解釋後端軟刪機制。操作需要同上 Admin／全站可寫、明確目標、expectedRevision 及 requestId。管理刪除與 unlist 不同：刪除後所有普通及 Admin 目錄、詳情、預覽及新選擇都不可見，不得再次 publish。

```json
{"assetId":"d16091e1-d7f9-4a12-b23d-10fe265fdab0","expectedRevision":4,"requestId":"028824c4-c9fe-4aba-a4ee-92f75247fadb"}
```

```json
{"code":0,"message":"Success","data":{"id":"d16091e1-d7f9-4a12-b23d-10fe265fdab0","revision":5,"deleted":true}}
```

同一交易設 visible=false、deleted_by/deleted_at、visibility actor/time，遞增 revision 並保存更新者及最新 mutation receipt。正確最新重放可自已刪 row 得到原 receipt；其他已刪請求 404，revision 衝突或同 requestId 不同輸入 409。現有 PG row、MinIO bytes、model/preview manifest 與已儲存組裝引用保留；不觸發物理清理，不使歷史組裝失效。現有 robot_library_assets 欄位即足夠，不新增 migration 或資料表。
### 3.18 POST `/api/v1/library/replace` · 更換模型檔案

管理者於現有編輯表單可選擇新的模型檔。未挑檔仍使用 `library/update`；挑檔後只送一次 multipart `library/replace`，原子更新檔案及同一份 metadata，禁止先送 update 再覆寫檔案。儲存期間顯示進度或等待，按鈕防重；失敗保留舊目錄及檔案。共享 Admin 及全站可寫（context.libraryAdmin）才可操作；當前隊伍唯讀不影響共享管理，普通使用者不顯示入口。

| 欄位 | 型別 | 約束 |
|---|---|---|
| file | binary | 真實 GLB／URDF／ZIP／7z；同 upload 的格式、最大 32 MiB 與安全檢查 |
| assetId | UUID | 既有未刪、ready 目錄 assetId |
| expectedRevision | integer | 目前 revision |
| requestId | UUIDv4 | 同一次替換穩定識別 |
| name | string | 同 update 名稱規則 |
| vendorId/categoryId | UUID | 兩個字典項目皆 active |
| mediaSha256 | string | 新檔案實際 bytes SHA256，服務端重新計算確認 |
| referenceUrl | string/null | 同 upload 的 URL 欄位驗證；可省略（清除） |

multipart 示例（`@arm.7z` 表示 file part 的實際二進位）：

```json
{"file":"@arm.7z","assetId":"d16091e1-d7f9-4a12-b23d-10fe265fdab0","expectedRevision":5,"requestId":"2b4fa203-7c0d-41b5-861a-14e9ba5a7780","name":"Robot A","vendorId":"173e6640-6534-41f2-bd68-ad099652de6d","categoryId":"98ec258e-fdfe-46ba-9e15-73a655140ca0","mediaSha256":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","referenceUrl":"https://vendor.example.invalid/model"}
```

```json
{"code":0,"message":"Success","data":{"id":"d16091e1-d7f9-4a12-b23d-10fe265fdab0","revision":6,"name":"Robot A","vendorId":"173e6640-6534-41f2-bd68-ad099652de6d","categoryId":"98ec258e-fdfe-46ba-9e15-73a655140ca0","referenceUrl":"https://vendor.example.invalid/model","format":"7z","visible":true,"status":"published","ready":true}}
```

後端先在既有 retired_creations 有界清單保留獨一候選 fence／creation 路徑（處理上限 15 分鐘；退休清單上限 16 筆、預留前須少於 15 筆，否則回 503），在交易外讀取並驗證真實新檔案 magic、依賴、尺寸與關節 metadata，重新產出有效七視角 PNG 及完整 manifest；不返回 GLB/URDF 或 MinIO 路徑。最後交易重驗 Admin grant、全站寫入政策、未軟刪、當前 revision、候選 fence、taxonomy 及名稱碰撞，CAS 一次切換整套 metadata、model、七視角與 manifest；assetId 及原上傳儲存根不變，revision+1，原 published/unlisted 狀態保留。異常、逾時、過時 revision、目錄同時刪除或授權撤回不可讓半套檔案可見；最新確切 request 重放原 receipt，不同內容重用 requestId 或 revision 衝突 409。

歷史組裝使用既存 immutable pins，不改成新模型。舊的 creation prefix 只有在成功切換後進入既有 retired_creations 回收流程（仍被引用則保留並延後重試），安全期至少一小時且重新確認無當前目錄、已保存組裝或活躍候選引用，方可移除；無法可靠證明的歷史或未版本化路徑保守保留，不因失敗、斷線或替換立即刪除。候選失敗及崩潰由既有有界回收機制處理。無新增 PG migration，使用既有欄位。
### H · POST `/api/v1/system/ready` — 仅内部运维探针
请求空body/{}，非公共Client API；现有实际方法执行 `db.check_schema()` 及部署注入 readiness_checker；成功HTTP200 `{code:0,message:"Success",data:{ready:true}}`，失败HTTP503。需检查部署 readiness_checker实际包含范围，不能假称每个依赖都已测；非公开路径。实际公司网关只允许可信probe工作负载，不能用通配/public route绕过认证。禁止为K8s便利公开路由或报告未经测定的依赖/模型服务ready。PROD未完成官网身份或生成服务联合验收，必须显示相应外部门槛，callback仍默认关闭。不要把业务probe自身成功当成7服务全部网络和真实AI都ready。

## 4. 嵌套类型、参数及实际边界
### 4.1 Common
- UUID canonical；requestId V4用于新mutation；active/boolean严禁字符串coerce；revision为safe js integer 0..2^53−1。Optional null允许字段见接口。
- Page: page默认1/≤100000、pageSize9/18/36；total非负整数，items最多pageSize。
- Permission{canRead,canEdit,canSubmitRegistration} 真实布尔；WorkspaceOption{id:uuid,teamName:string,role:Permission}。access context独立于model data。
- Option{id,slug,displayName}；ConfigItem{id,group,key,displayName,value,revision,active}；普通public groups safe allowlistedvalue；其他Admin配置不含secret。
- AssetSummary{id,revision,name,kind:single/assembly,source:ai/upload/assembly/library,format:glb/urdf/zip/7z/assembly,availableViews:[真实6或7或空],calibrated,locked,editable,createdAt,updatedAt}；动态 metadata optional originalTriangles/renderedTriangles/approximate、dimensionsMm。库项附 vendorId/categoryId, vendor/category slug, vendorName/categoryName, referenceUrl; Admin unlisted明确 visible/status；普通组不暴露storage、model URL或mesh。AssetDetail附可用 links/controls/jointPreset 与经校准metadata。Control见第三份Render规范，SI单位。
### 4.2 RuntimeSettingsPartial
| 字段 | 范围 |
|---|---|
| workerMaxActive | int 0..1000（legacy及Image技术/任务限制；Text callback不以此长期占用） |
| maxActive | int0..10000（global/source） |
| maxStarts | int0..1000 |
| windowSeconds | int1..86400 |
| leaseSeconds | int30..3600 |
| heartbeatSeconds | int1..300，2×小于lease |
| pollSeconds | int1..300 |
| busyBaseSeconds/busyMaxSeconds | int1..60，base≤max |
| busyAlertSeconds | int1..86400 |
| busyCooldownSeconds | int1..3600 |
| executeDeadlineSeconds | int1..120 |
| dispatchGrantWindowSeconds | int2..300，>executeDeadline |
| reconcileAfterSeconds | int1..86400 |
| reconcileIntervalSeconds | int1..3600 |
| providerProtocol | receipt_v23/callback_v24; source只限image_video/text |
| admissionOpen | boolean; source只限image_video/text |

RuntimeItem = scope + revision + 上表非null完整字段；global mode字段只读、不能变成独立provider；所有update任意无效组合业务422，不让配置删除历史窗口以超发。实际lease/fence、pending timeout、unknown/stop semantics见Image/Text各自详细文档。
### 4.3 Storage manifest（仅私有，不返C）
每份源存在实际bucket/key/bytes/hash/contentType，另可能 extra files与assembly dependency mapping。对已分配对象key做严格安全ASCII与path验证，不接任意外部URI、路径穿越；读取后校验实际bytes、sha、mime、归档和png。源资产 revision 和 assembly保留依赖独立。Asset ID不等于对MinIO的直接访问权；对象桶只服务账号能访问。
### 4.4 业务错误总览

| code / transport | 意义与前端策略 |
|---|---|
| HTTP401 | 官网凭据缺失/无效；不使用默认demo |
| HTTP400/413/415 | 语法 malformed/raw invalid、超限或类型不合法；不反复重试 |
| business403 | 无权限/非法workspace/锁定素材/Admin-only；warning，不泄露 |
| business404 | 授权查不到/删除/未发布/不支持view，不泄露他队ID |
| business409 | stale revision、同ID-不同fingerprint、配置gate/正在保存；回读当前状态 |
| business422 | 参数/内容/格式/超具体预算/名称约束非法，原英文warning |
| business502/503 | 上游/存储/权限服务暂时不可用；有界重试same id，不假成功 |
| transport HTTP5xx | Axios error，未知保存结果先原ID replay/查当前state |

## 5. 生产实施机制
### 5.1 身份与PG锁
每次公开访问真实token官网校验；含long I/O的导入、库发布、资产detail/preview及editor save在返回/最终事务前fresh verify或事务内 roster/Admin observation guard。跨队管理员显式workspace，上游撤销/离队后禁止继续；所有configuration mutating Admin endpoint需要当前Admin观察状态最终recheck，不能仅信请求开始时的布尔值。Role观察数据只能减权限不增权限。所有Admin mutation、unlisted显式读（查询、详情、PNG最后回读）在实际事务中先检查当前admin observation FOR SHARE或等价锁、再资源锁；普通workspace读同事务检查NT与active PG roster，长I/O后fresh token同actor/workspace并在最终交易锁复验。当前adapter存在较慢的旧正向Admin响应比后来的负向响应晚到重新grant竞态：在IdP请求开始前从PG取统一时间watermark，观察按actor advisory lock核对最近已持久的验证开始时刻watermark；即使未见active grant，负观察也须留下有界否决watermark而非直接return；旧请求开始于已观测的较新验证之前且后到的正claim一律不给principal Admin（fail closed），不得重新打开grant。最小migration0007只在现有workspace_role_grants增加 `observed_at timestamptz NOT NULL DEFAULT clock_timestamp()`（历史以coalesce(revoked_at,granted_at)迁移，按nt/role/observed_at索引若实测查询需要），不添表；授权/撤销实际事件时间仍保留原 granted_at/revoked_at。IdP请求开始前从PG取得start timestamp，网络调用在DB事务外；完成后始终先拿actor advisory lock，读取最新observed_at与当前active。若start<=最新observed_at，则旧观察不改表，旧正claim本请求effective_admin=false，旧负claim本身false、不得取消后来已合法授权。新正且active更新observed_at，无active则新增实际grant；新负且active真实撤销并更新observed_at，无active已有撤销行更新最近否决watermark而非无限insert；从未有行则仅一条明确标记deny-observation、granted_at=revoked_at同一DB时刻的非active墓碑（不声称真实授予），后续更新watermark而不追加；新regrant保留旧否决记录，latest overall watermark仍防较早正claim恢复权限。审计函数返回effective_admin，Principal和可跨团队查询使用effective而不是raw isAdmin；实际当前own-team普通成员权限独立。统一事务guard在角色锁/业务锁顺序一致时校验当前Admin有效，downgrade停全写入并拒绝安全水位历史丢失。测试两个replica延迟true→后发false、后发true重授予→旧true到达、旧false→新true、从未Admin否决墓碑、parallel true、时间戳相等fail closed；合法新授权可正常恢复。此为本地观测竞态防护，不证明IdP返回线性一致；真实上游fresh/no stale缓存或官方单调role/revision需正式联调验收，无法保证时关闭Admin写入口。无正式认证环境时fail closed；实际 website resolver由同事交付，本机用隔离模拟负向权限测，明确标识未测真实SSO。

### 5.2 配置、运行许可及幂等
config group/key及display名称约束以PG advisory lock+唯一索引；普通用户不能读任意public group内管理员误填的秘密，采用字段白名单而不是浏览器隐藏。runtime更新只对合法组合、同事务global→targetscope，共享window并发限制；保持Text源切换独立、Image来源保留已有计数，不能为恢复未知任务强制释放名额。数据库现有9表与receipt字段足够，不引入不必要队列/分布式锁；具体历史idempotency仅最近mutation或持久创建/保存receipt，现有实现不是无限期所有变更重放。明确测试多Pod重复同key、同scope跨role、CAS conflict、lost ACK。

### 5.3 导入/发布/软删除
输入sha真实验证后按合规slug/UUID选择private key，候选创建owner/lease/fence，实际 Render/MinIO结果全部写完并校验，source metadata/图可读且仍授权才PG ready/saved。取消/异常不得删除已提交对象；候选明确失败/到期且无live ref后GC。Robot Library先 unlisted，再admin查看并publish，禁用taxonomy影响新绑定但历史合法依赖保留；完整素材真正ready及可读才允许publish：校验model descriptor与model_key、精确6/7视角角色/key、符合格式的actual MIME、实际完整PNG（新七512×360 RGBA单帧，历史6兼容安全尺寸）、metadata JSON真实rig/dimensions/control及允许extra roles；仅验存在或hash不够。普通目录不返回unlisted，Admin显式draft筛选，不允许浏览器直链模型本体。软删除逻辑隐藏但MinIO/DB保留，已有已保存组装pin不受破坏；物理清理只按既有合法候选/生命周期策略，非用户软删副作用。

### 5.4 发布/监控
同源TLS/网关白名单，正式SSO、Admin权限、PG roster、私有MinIO IAM及Render真实资源是上线实际验收。运行API提供内部readiness不作外部公开健康。每个业务endpoint记录低基数route/code/outcome、延迟、PG lock/connection wait、上传/MinIO/Render失败、generation source active/backlog/unknown、config mutation/audit、目录权限/拒绝、GC/lease；不记录token、原始模型/用户prompt/秘密key。告警由实际baseline配置，认真实证据后再切换callback/strict Render flags；失败不假成功。业务错误返回英文标准message，UI本地18语言只翻译静态文案，不翻译backend英文错误。

## 6. 实施范围（待架构/后端严谨审查）
API：按现有routes补齐一致schema和admin unlisted query/detail/preview、current role复核/弱校验边界、真实导入、ready、错误和测试，优先复用现有9表与PG字段；若需新字段必须证明必要性。Frontend：正式locale/static文案、Admin稿件筛选及真实发布、分页和保护图、组队/报名入口、错误与状态；不更改生成和编辑已确认契约。Render：若平台导入接口暴露实际归档/7图不一致则具体修复，避免重复重构。官方website/真实AI模型服务不在这三个仓库，另有正式联调门槛。

## 7. 验收与交付
| Gate | 场景 |
|---|---|
| G1 machine | 15公开POST+1私网POST、schema/envelope、合法请求与负边界、每个真实route inventory |
| G2 role | 真实模拟官网claims、zero/multiple/default team、explicit Admin、撤销与队伍inactive、跨scope、token/重复headers、非admin draft |
| G3 configs/runtime | 名称重复与NFKC、public value投影/无secret、软禁用、revision/receipt并发、无效limit、两来源独立drain/rollback；不超发 |
| G4 asset/library | 真PG+MinIO+Render上传GLB/URDF/7z/ZIP、hash mismatch/size/malformed multipart、重复request、published/unlisted显式目录、权限撤销再读取，6/7/thumbnail，真实引用/软删，source pins和GC |
| G5 browser | 工作台Step1–4、Task/模型/库搜索/分类/分页+dropdown、Admin上传→draft预览→publish、错误/重试、18locale、软删、报名外部入口权限；没有可下载原始资源 |
| G6 deployment | 真官网SSO/roster/registration实际contract、MinIO/IAM、gateway私网隔离、真provider、目标CPU/GPU/压力与故障，外部未测不把本机合成评价当成通过 |

必须记录三仓 exact SHA、实际命令、真实测试count/skip、环境/资源、错误修正。最终三仓 main push只在与上一阶段证据集成通过、无已知阻断级缺陷时进行；如正式 provider/官网上游未能参与，则候选可在默认关闭新协议的条件下交付源代码并明确外部上线事项，不能越界代部署公司正式生产。

## 8. 实现与本机验收

**Stage4真实本机验收记录（2026-12-24）**：候选API e05758fad19b067c2725cf86b5a868a53030ac78（0007、新增metadata/上传保护、编辑器实时scope与测试fixture修正），Render 1255c56a2345984a050f7ba7539eedf015aa86db。实际独立Docker PostgreSQL、MinIO、CPU VTK 联合验收38/38：Stage4 3项/10.03s；Stage1–3综合回归6项/37.18s；PG schema、migration与generation 29项/30.84s。覆盖两份API/DB实例交错的权限观察、撤销和再次授权、旧Principal拒绝、目录草稿/配置字段隔离、真实损坏ISO和缺少role拒绝、畸形multipart、源模型依赖、两生成回调与数据库并发。前端605a6034144f3ea18ce8f811986e11621b3bab1d：49单元、TypeScript/Vite、实际Chromium UI及18语言通过。四份OpenAPI验证器一次连续通过。此前旧合成fixture缺少admin_grant_id，测试修复后全套重测通过，生产授权未放宽。真实官网、客户机器/正式GPU服务、部署环境压测仍为G6。该记录为中间验收快照；最终验收见下方。

**真实浏览器联合验收：** Frontend 352b5d85e580dcd382216646b0e8ca96575a571c（runtime 605a603，新增可重复测试与CI），使用已构建生产页面 Chromium→实际 Backend API c4ab664→PostgreSQL/MinIO/CPU VTK，71 次规范POST，4.132s；只有官网SSO身份是测试替身。验证管理员上传、厂商/分类、安全草稿与七张512×360真实视角图；普通用户403；发布/撤回 revision 0→1→2；普通用户实际上传、改名、软删除 revision 0→1→2；浏览器没有接收GLB/URDF原檔。前端49项单元、生产构建、18语系与新增CI测试通过。

**最终本机释放门槛（2026-12-24 03:21 UTC+8）：** 原样运行已更新的CI release verifier，176/176通过（122.11s），JUnit零failure、error、skip。实际API f4a17ae262904d9d3fdaa40b2d01c673ee2edbde，Render 1255c56a2345984a050f7ba7539eedf015aa86db；使用独立真实PG/MinIO/Linux CPU VTK（1CPU/2GiB，固定依赖镜像与真实源码绑定）、合成HTTP上游、原生7图、HTTP ingress/retry、dense及元数据、权限和并发。初次3项失败均为测试跨平台编码/请求契约问题，修正后针对性3/3（12.14s）再完整重测。所有测试容器OOM=false，且已清理；仅TestClient已知弃用警告。独立四API machine verifier及V2.3 146 assertions、完整Ruff均通过。真实浏览器合并门槛亦通过。CI定义已升级；这是当时的阶段证据；最终三仓均于2026-12-24通过远端 CI，最新完整 API 验收290/290见执行计划。此版本符合本机代码交付门槛，正式上游/SSO/目标环境仍需G6。

**V2.4 安全加固補充：** 公開 Workshop API 可選擇 `X-Expected-Workspace-Id`（canonical、非 nil、全小寫 UUID），僅在不提供 `X-Workspace-Id` 的隱式隊伍範圍使用；兩者並存／重複／非法為403，有效 UUID 與官方當前預設隊伍不一致（含無可用隊伍）為409，要求重新取得 access/context。此標頭只檢查，不授權、不切換隊伍。JSON body 以20秒總接收期限、公共16／私有 callback 4 個接收槽控制慢速／不完整請求，超時 HTTP408，容量滿 HTTP429；接收槽於實際 handler 執行前釋放，與生成任務或長 I/O 無關。新 Text/Image 交付的512×360、單幀8-bit RGB／RGBA PNG（每張 ≤8MiB）在任務驗收、已儲存 AI 資產檢視都採相同實際解碼規則：拒絕 APNG、CRC 不符及 IEND 後殘留內容；原本私有 Render 規範的嚴格 RGBA 不放寬。

### GLB 編修功能查詢相容擴充

`POST /api/v1/access/context` 的 `data.features.surfaceCut` 為選填布林功能旗標，表示後端是否已啟用表面裁切並且現行 workspace 可編輯。尚不代表任一資產都可裁切；仍須以 Surface Cut API 的 capability、資產來源、revision、授權及原生資源檢核為準。舊客戶端須將缺少旗標視為 false。原始模型不回傳瀏覽器；實體挖空不在本次生產契約。


### 模型名稱預檢（生成任務）
建立任務前，工作區名稱鎖序列化比對既有儲存、上傳中及待驗收模型名稱；重複名稱回傳 HTTP 200、code=409、message="This model name is already in use in the workspace."。名稱比較採 NFKC、空白正規化、casefold。原 requestId 重放不受新名稱檢查影響。Text2CAD 在 promptCheck 前檢查並於真正排程時再驗證。
