# Robotic 3D Workbench — 全平台上線驗收矩陣

分支 `fix/workbench-20261229`｜主線合併門檻（非已上線宣告）。三倉同一分支驗收，PG head 0017（10 表／124 欄）。以下以 2026-12-29 最終同版本實測記錄為準（API 9ca26d2、FE 511329d、Render 21a04de）。實機是指真實 Browser／API／PostgreSQL／MinIO／CPU Render 的測試鏈路；外部 Image2CAD、Text2CAD 若用 fixture，**僅驗證契約與平台流程，不驗證 SAM3/SAM3D/Gemini 生成品質或正式公司環境**。

### 判定／證據規則

- **已驗**：本次分支精確確認測試結果，必須引用實際 run、commit、截圖或 log；**待跑**：已具測試但未取得本次執行結果；**缺證**：未有足夠真實端到端、實際操作或代表模型的證據；**外部阻塞**：公司服務、部署資源或素材未提供。測試只到 API／unit 不得標成視覺或端到端通過。
- API 路徑下表 `W/` = `/api/workbench/v1/`，`I/` = `/api/image2cad/v1/`；外部 Text 及私網 Render 以各自現行 OpenAPI 路由為準。成功 JSON `code=0`；業務錯誤 `code≠0`，PNG/MP4/下載是相應 binary，不以畫面「成功」代替回包驗證。
- `API tests/`、`FE tests/e2e/`、`Render tests/` 是三倉內路徑。涉及 DB／MinIO 驗證應獨立確認權威交易狀態、引用及物件內容，不直接對正式公司資料做 destructive 測試。

| 模組／操作（逐項點擊） | UI 預期、失敗與邊界 | API／PG／MinIO 預期 | 現有測試映射；狀態 |
|---|---|---|---|
| 登入／重整／登出、過期、未入選 | OAuth2 導向；不要求 token；未入選獨立拒絕頁；過期不得顯示前一使用者資料 | `W/access/context`; 依 OAuth 身分查 `team_workspaces`,`user_roles`，不寫資料；無 token/raw key 洩漏 | FE `workshop-session-identity`, `workshop-proxy-auth`, `workshop-real-platform`; API `test_internal_auth`, `test_workbench_dec29_http`；**已驗：FE signed/session tests、真 OAuth2 與無資格隔離；公司 SSO 實際租戶待公司聯調。** |
| 多隊伍、預設／切換；管理員跨隊 | 左下角啟用光點、下拉非彈窗；切換刷新資產/任務；競態與 stale response 不得跨隊；header 顯示 NT | `W/access/context`, `asset/list`, `job/list`; team/role 每次授權，無 DB mutation；MinIO 不跨隊 | FE `workshop-workspace`, `workshop-admin-scope-real`; API `test_workbench_schema122_http`；**已驗：真 signed 多隊預設 Alpha、切 Zulu、跨隊 403；stale/競態 FE 與 API。** |
| 首頁與唯讀模式 | Step1–4 保留，高亮 Robot Library／我的模型；禁止寫按鈕 hover+toast「僅可瀏覽，無法操作」；admin 不受唯讀限制 | `W/access/context`；唯讀直接寫請求也應拒絕，無寫／無 object | FE `workshop-readonly`, `workshop-visual-parity`; API `test_workbench_schema122_http`；**已驗：真 admin 切唯讀、PG flag、member 403 revision 不變、admin bypass；FE hover/toast 與布局。** |
| Admin 帳號管理／NT 搜尋 (#5) | 頭像入口；super admin 可新增／刪普通 admin；普通 admin 不管理 role；搜尋提示實際支援欄位，大小寫不敏感 | `W/role/list/create/delete`; `user_roles.nt` lower 查詢；role=admin、priority 0/1；限制超級管理員刪除；無 MinIO | FE `workshop-management`, `workshop-admin-scope-real`; API `test_workbench_dec29_http`, `test_workbench_schema_migration`；**已驗：真 super-admin UI grant/revoke、普通 Admin 無 role/list、priority0 不可刪；PG lower NT/role。** |
| Admin 隊伍查詢／唯讀設定 | 搜 team/NT/name、成員不錯位；只查詢、設唯讀，不提供隊伍 CRUD；更新失敗還原 | `W/team/list,set-readonly`; `team_workspaces` readonly/audit，無 MinIO；競態重新授權 | FE `workshop-management`, `workshop-pg-schema`; API `test_official_roster_import`, `test_workbench_schema122_http`；**已驗：真 team search、切換與 PG 狀態/復原；FE 多 NT 排版及 API CAS。** |
| Config／可調額度 | 管理員字典增改刪邊界；不暴露維運內部設定；runtime 若有管理入口需保存／錯誤確認 | `W/config/query/upsert/delete`, `runtime/query/update`; `common_configs`,`job_runtime_config` CAS/型別驗證；無 MinIO | API `test_metadata_schema122_pg`; FE `workshop-management`,`workshop-library-taxonomy`；**已驗：PG/HTTP config bounds、實機 preflight 改 DBA 限制不呼叫 Provider。無新增 runtime 管理 UI。** |
| Robot Library 瀏覽、分類／廠商、搜尋／清除／多選、卡片 | 數量、tag、ISO 第一、預覽檢視 icon、長名稱與多欄不亂、空結果；未發布只 admin 可選 | `W/config/query`, `asset/list/detail/preview`; 公開只 published 且 not deleted；無寫 | FE `v24-library-visibility`, `workshop-library-taxonomy`, `v24-preview-views`; API `test_v24_iso_schema_pg`, `test_v24_metadata_contract`；**已驗：真 admin/member ISO gallery、未發布 gate、FE facet/search/多欄/卡片視覺。** |
| Robot Library 管理員匯入／編輯／發布／刪除 (#6,#8) | 預設去副檔名、拖放區、搜尋／新廠商分類；進度；編輯僅 metadata，不替換模型；發布/未發布與刪除限制 admin；一般使用者不顯示下載 | `W/library/upload/update/visibility/delete`, `config/query/upsert`, `asset/preview`; `robot_library_assets` 狀態/audit/soft delete；MinIO 原件/七視角+依賴保留；錯誤無半套資產 | FE `v24-library-real`,`library-admin-local-preview`,`workshop-vendor-archive-real`; API `test_workbench_real_minio_pg`,`test_v24_upload_boundary`,`test_v23_native_archives_e2e`；**已驗：真 PNG/GLB/URDF+STL、publish/delete/download/metadata API與 PG/MinIO；FE 編輯/拖曳。公開原廠 13 套已跑，指定公司原檔仍未提供。** |
| Robot Library 外部官網連結 (#10) | 只顯示 DBA 啟用連結、順序；無 UI CRUD；安全 URL，正常布局 | `W/config/query`; `common_configs` robot_library_link，HTTPS/HTTP 驗證；無寫 | API `test_workbench_dec29_http`; browser `dec29-browser.mjs`；**已驗：真 DBA link 讀取/呈現與 unsafe URL拒絕。** |
| 我的模型：匯入 GLB/URDF ZIP、名稱、下載／邏輯刪除 | 合法 GLB 不因 optional extension 被誤拒；壞檔、外部 URI、超限提示；名稱可正確聚焦與錯誤；軟刪隱藏；Admin 可收集下載 | `W/asset/import/list/detail/rename/delete/download`; `assets/team_assets/file_ops` + atomically published model/preview keys；軟刪不真正刪除，禁止越權存取 | FE `workshop-generated-glb-editor-real`,`workshop-real-platform`; API `test_workbench_real_minio_pg`,`test_workbench_dec29_http`,`test_v24_upload_boundary`; Render `test_glb_preview_compat`,`test_glb_save_compat`, `test_glb_material_render_1229`；**已驗：真 FB_ngon/URDF 匯入存檔及重開、重名/rename/soft delete PG 與來源；安全邊界/外部 URI 原生與 API 測試。商用專有 extension 非全保真。** |
| 七視角卡片與 popup、切換全部視角 (#7) | ISO 第一、七張正常 spacing、各 view 按鈕切換；缺圖保留實際可用視角不造假 | `W/asset/preview`, `job/preview`; PNG 內容與實際模型，無 DB 改變；MinIO 精確 key read | FE `v24-preview-views`; API `test_v24_iso_contract`, `test_v24_iso_schema_pg`; `dec29-browser.mjs`；**已驗：真 4 種生成與 library 七 PNG，ISO 首位；FE gallery 回歸。** |
| 3D 編輯器打開、選取、相機、常駐視角 (#2) | 3D 原版風格；相機 orbit/pan/zoom/reset；7 views 展開持續，只有球再點才合；hover 可讀；保持姿態；前後 canvas width/height 一致、無截斷 | `W/editor/open/frame`; private Render，實際 viewport／PNG，不下發原始模型；僅讀無 PG/MinIO 寫 | Browser `dec29-browser.mjs`, FE `workshop-editor`,`canvas-grid-parity`; Render `test_frame_viewport`；**已驗：真持續七視角、orbit/pan/zoom/reset、viewport PNG 尺寸/序列確認。** |
| 3D 選取、位移、旋轉、數值/等比/非等比尺寸、撤回重做 | 選中高亮；拖曳只鬆手時要求重渲染；取消和撤銷恢復值；Robot Library 不允許縮改；數值 invalid 拒絕 | `W/editor/frame`；姿態留在前端未保存，無 PG/MinIO mutation；Render 準確輸出 | FE `workshop-scene-history`,`workshop-editor`,`workshop-generated-glb-editor-real`; `dec29-browser.mjs`；**已驗：真位移/旋轉/selection layer、尺寸數值與 undo/redo；其他等比/非等比及鎖定 FE/API/Render 測試，未逐公司模型操作。** |
| 3D 量測 | 兩點距離／單位，hover 不令模型消失；離開取消清線；空白處拾取不崩潰 | `W/editor/frame` private Render picking，前端展示結果；無寫 | `dec29-browser.mjs`; Render `test_frame_viewport`；**已驗：真人工兩點 23.37 mm、hover 模型不消失；Render picking 邊界測試。** |
| 3D URDF 關節、夾爪、混合 GLB/URDF 組裝、增刪零件 | joint slider FK、相機不變；組裝子模型可選、可增刪／nested；面數超限安全提示，不截断 | `W/editor/open/frame/save`; 保存時 `assets/team_assets/file_ops`，完整 manifest/依賴、revision CAS；MinIO 原子替換候選 | Browser `dec29-browser.mjs`; FE `workshop-nested-assembly`,`workshop-editor-capacity`,`workshop-dense-real`; Render `test_assembly`,`test_scene_budget`,`test_urdf_glb_visual`；**已驗：真 hinge slider/FK、保存重開，GLB+URDF 交互 FE 與實際後端；公司大型混合組裝壓力仍待實機。** |
| 3D 裁切 (#1)：矩形／圓橢圓／多邊形、preview/cancel/apply | 僅支援模型顯示入口；直接拖畫；深度、提示、預覽與取消不破壞 live；apply 後保存並重開；實體挖空不在本次上線範圍 | `W/editor/surface-cut-capability/source/preview/apply`, `editor/save`; preview stateless receipt，驗證 actor/team/asset/revision/TTL；正式 swap 與退休舊 keys 走 file_ops | Browser `dec29-browser.mjs`; FE `workshop-surface-prism-v2-real`; API `test_surface_cut_contract`,`test_workbench_file_ops_boundaries`; Render `test_surface_prism_v2`；**已驗：真 ellipse/polygon preview、before/after/cancel、rectangle apply/重開；1M tri/4M texture 有安全邊界，不是挖空。** |
| 保存／名稱 (#3,#4)：尺寸或整體組裝、覆寫／重開 | 未填名稱，明確錯誤＋聚焦，非無聲禁用；重名不覆寫；busy/失敗可重試；FB_ngon/材質/貼圖與匯入通用 parser；發布確認 | `W/editor/save`; `assets` revision、actor/updated_at、file_manifest；同交易 file_ops commit，失敗 live 保留；來源 immutable | Browser `dec29-browser.mjs`; API `test_workbench_dec29_http`,`test_workbench_file_ops_boundaries`; Render `test_glb_save_compat`; 完整同時競態、所有 codec 的真頁面重開需證 |
| Image2CAD 單圖：選檔、mask 點、清空／重試、視覺預覽、提交 | DB 目前大小限制；無名/重名提示；points 編碼、分割一直可見；成功呈現真遮罩、三次 BUSY 退避；不可先建立 job | `I/image/segment`; A 無 Workbench DB/MinIO；正式 `W/job/create` 才寫 input + `generation_jobs/job_execute_log/file_ops` | FE `segmentation-sample`,`imagecad-interactive-busy`; API `test_generation_selection_multipart`,`test_multi_image_generation`,`compose/test_producer.py`；**已驗：真單圖分割 UI、生成/採納及來源 SHA；3次 busy/拒絕契約；實際 SAM3D 仍外部阻塞。** |
| Image2CAD 多圖 (#11)：新增／刪卡、每張獨立點與 mask、排序、確認提交 | 功能 flag off 隱藏；同一物件 2–8（DB 可調）；任一圖未成功不得送；大小、count、mask、digest 錯誤；全部確認才一筆 | 每圖 `I/image/segment`；`W/job/create` 有序 repeated file+views；原始 ZIP+SHA、selection；一 job，一 attempt，GC normal | Browser `dec29-browser.mjs`, FE `workshop-multi-image`; API `test_multi_image_generation`；**已驗：真 carousel/drop/clear/delete/add、每張 mask、唯一 job、實際來源 SHA；真 PG/MinIO；多圖模型能力外部阻塞、預設 OFF。** |
| Video2CAD (#9) 上傳／取幀／分割／傳播／帶 mask 播放確認 | 先檢查 live DB MB/秒；分割與傳播兩按鈕；播放真 MP4 後可生成；tracking loss/canGenerate false 不送、BUSY 3次、過期重選；Pod 無狀態 | `I/video/upload,segment,propagate,preview`; 無 PG session；provider shared private MinIO 60min、原始 PTS；正式 `W/job/create` 一筆、既有 16 PNG masks | Browser `dec29-browser.mjs`; API synthetic `compose/test_producer.py`；**已驗：真兩步操作、MP4 decode/play、16 masks/job/persistence；synthetic 跨 app/restart/TTL/VFR；公司多 Pod 實際 provider 外部阻塞。** |
| Text2CAD：範例、問答、單多選／自由文字、確認 Y/N、重新開始、超時 | Markdown 安全渲染；左側引導、右側保留原功能；動畫持續、不要刷新；pass true 才可送；5min configurable；失敗重試，無對話 PG | PromptCheck 現行私網 route；歷史前端組合；`W/job/text-create` 僅保存最終 prompt；Worker/callback 原契約 | FE `v24-prompt-real`,`v24-text-contract`; API `test_v24_prompt_check`,`test_v24_text_callback_source`；**已驗：真 6 輪 single/multi/custom + N/Y，分開 pass/final create、唯一 job/URDF/PG prompt，無 history；FE timeout/status 動畫；實際 LLM 外部阻塞。** |
| 任務隊列：搜尋/狀態/類型、查看、輪詢、預覽、失敗重試、採納／放棄 | 狀態一致；搜索不推擠；七圖 ISO first；採納後開編輯；discard 不進資產；重試狀態明確 | `W/job/list/detail/preview/retry/decide`; job/attempt/asset 狀態交易一致；MinIO input/artifact lifecycle；不製造第二筆 job | Browser `dec29-browser.mjs`; FE `prototype-v2-task-polling`,`workshop-real-platform`; API `test_generation_schema122_pg`,`test_generated_delivery`；**已驗：真失敗 retry 同 job 兩 attempt、重送 replay、discard cancel/confirm、PG retained state、採納；設計無 active-job cancel endpoint。** |
| Worker 派送／claim/callback、超限、Busy、重啟、晚到／重送 | Queue 正確顯示 pending/running/ready/failed；不重複完成／超發，失敗可見 | `W/internal/job-callback` 私網；job_execute_log、runtime quotas、dispatch/execution identity；生成資產 MinIO 及 receipt 驗證 | API `test_generation_schema122_pg`,`test_v24_callback_core_unit`,`test_workbench_worker_health`,`test_workbench_dec29_http`；**已驗：真 PG/MinIO worker 與 synthetic provider 回調、重送/晚到/忙碌/quota/撤銷 gate；正式 provider 外部阻塞。** |
| 來源保留（0017）與 GC | 採納/改名/編輯/剪裁/邏輯刪除後來源不變；廢棄才按 retention 清理；不曝原始 keys | `assets.source_material`, file_ops GC fence；最終 prompt 或原始照片 asset-owned ordered descriptors，視頻/mask 無長期資料；GC 保護 model/source 及仍引用鍵 | API `test_asset_source_provenance_pg`,`test_workbench_real_minio_pg`；**已驗：真 253 gate 含 5 組 loopback MinIO provenance、原始照片/文字、stale/retry/partial failure/GC/soft delete。真 Browser SHA/Prompt/Video NULL、重開和無 key 洩漏。** |
| 部署、liveness/readiness、認證、日誌、內網路由 | 未就緒不路由，失敗可排查；無 NGINX API 重轉發；瀏覽器不能直達私網 callback／Render | `/health/live`, `/health/ready`; readiness PG/schema、依賴；OAuth2 upstream + x-api-key；console log 無 sensitive object URLs | API `test_compose_deployment`,`test_workbench_health_probes`, `test_workbench_worker_health`; FE `gateway-compose`, `gateway-vite`；**已驗：真 Compose + OAuth2/Dex、健康 probe 與 Render native stall 503、自動重啟信號；公司 K8s 部署與容量待現場。** |


### 20 次 review（分工交叉審查、具體發現與回歸）

| # | Review 主題 | 實際發現、修正及驗收 |
|--:|---|---|
| 1 | PG schema / migration / audit | 0017 單欄 tagged snapshot、10 表124欄；migration 回填已知 Text prompt、拒非法 JSON、路徑／上限、保留 COMMENT，exact readiness。真 PG backfill、fresh schema 與 253 no-skip release。 |
| 2 | Authorization / NT / Team / readonly | lower-case NT 及同權限鎖；真 signed member/ineligible/multi/ordinary admin/superadmin、cross-team 403、readonly revision 不變、admin override，role grant/revoke、priority0 不可刪。 |
| 3 | Idempotency / 命名併發 | 共用 NFKC/casefold/空白比較、種類前綴與 advisory lock；同時兩次不同字形同名只一 Job、import 409 前不寫、真 editor duplicate，不漏 partial。 |
| 4 | Worker dispatch／busy／callback stale | 並發、lease/dispatch fencing、callback replay、超時重試；關閉多圖不派新 ZIP、不阻礙單圖；真 PG 回調及 same-job 兩 attempt，UI retry/discard。 |
| 5 | Provenance PG/MinIO 原子性 | asset-owned 原圖 exact key + spool verified，>32MiB disk streaming，原圖預登記後 PUT，來源 + pending_review + job succeeded + file_ops transaction。真 MinIO 5 組含部分寫失敗、stale/retry、byte equality。 |
| 6 | GC / discard / soft-delete | 源圖與最終 prompt 不因模型編輯/rename/soft delete 消失；原 job image/video/masks 清理、discard 90d+grace，GC 保護模型與 source keys，真 PG/MinIO abandoned candidates、retention 測試。 |
| 7 | External contract / video / multi | 13 Image2CAD POST、4 stateless video routes、真 MP4 decode/VFR/TTL/cross-app、單張舊契約兼容、多圖 ZIP+有序 masks、Text checker pass 與 final submit 分開；37 Workbench POST + private callback，FE route inventory parity。真公司 Provider 尚未部署測試。 |
| 8 | Runtime DBA MB／duration | decimal MB、1–20 圖/1–200 影片/1–180秒、2–8張、衍生總大小；目前 DB policy 和提交 snapshot, ffprobe 實際 PTS，真 browser 前置攔截不呼叫 Provider；invalid/missing fail closed。 |
| 9 | Real integrated browser / deployment | 早期發現 fixture startup 過時 seed schema 已修；旋轉小件完全被 220mm cube 遮擋，真正 Render 層圖變化證實非 bug，移至 X260 後 composite/layer/undo/redo 都驗。Text harness 過時合併 response 修成兩筆 HTTP。最終 253 PG/MinIO/Render、24 live browser phases、363 browser requests、零 error/raw leakage。 |
| 10 | FE layout / visual | 15-page 靜態審查、1440/390 無橫向 overflow、標題/關閉按鈕與 spacing、文字對比 ≥4.5 檢核、七視角與隊列布局；實際 CJK 截圖核對。 |
| 11 | FE 鍵鼠與語系 | 鍵盤、焦點、取消、stale reply、reduced motion；18語系×9路徑162 PASS（含 zh-TW/RTL），角色視圖與移動版布局檢查。 |
| 12 | FE generation / 教學 | 單/多/影片 entry，拖放 carousel/clear/reselect/dynamic cap、MP4 metadata/playback。29 張由實際 browser 生成的 synthetic WebP，角色過濾、逐步自動播放/暫停/放大、root/subpath，修正移動版 header overlap；舊概念示意明確標註。 |
| 13 | FE editor 操作 | 31 frame request regression，選取/視角/hover/量測/undo/redo/cut；真 OAuth₂ browser 畫面與 Render 的實際 PNG/hash/viewport/selection layer，關節及修剪保存重開。 |
| 14 | FE 檔名與錯誤回復 | NFKC、必填 inline 提示、unique conflict；未知 response 重用原 request ID、修改已確認失敗內容新 ID，busy 保存不重複。實機 blank/duplicate/interlock，FE 503 回復測試。 |
| 15 | FE 安全與路由 | 普通 browser no GLB/URDF/ZIP/signed URL/MinIO keys/source descriptors；顯式 admin ZIP 才有檔案。route/tenant/role guards 及無資格獨立頁；363 request audit 零 leakage。 |
| 16 | Render GLB 支援與表面保真 | 公開代表 GLB 21/21 preview、19/21 exact export/reopen（非全部專有擴充精確衍生）；FB_ngon/高貼圖/材質進入一致相容層，不能安全重建原材質時保原件與 logical scale，不悄悄破壞。 |
| 17 | Render URDF 視覺零件 | 13 套公開原廠/91 PNG/101 visual links 實測，UR16e DAE 合法空 mesh placeholder 修復；nested GLB/DAE/STL visual/collision。指定公司內部檔案未提供，不能宣稱逐檔通過。 |
| 18 | Render 性能／畫布 | 700k frame budget，高頻 small scene 1.25×、dense native，單 owner 3→1 capture；camera、viewport、layers 共同 PNG 像素契約。實際變換與選取隔離；公司正式併發容量需壓測。 |
| 19 | Render liveness / resource | 持續 native stall 原 liveness 仍200已修成503，正常忙碌不誤殺；387 native tests、Docker smoke、5/5 1CPU/2GiB cut gates 綠燈。實際公司 K8s probe/資源未上線驗證。 |
| 20 | Native surface cut | 1M triangles／4M texture 安全上限，rectangle/ellipse/irregular polygon native preview, cancel, apply guarded source/hash/revision；真 Browser 及 native Docker 容量 gate 通過。不是 hollow/watertight solid Boolean。 |

### 精確版本與最終實測證據

| Evidence | Exact code / CI | 結果 |
|---|---|---|
| API / PG / MinIO / Render release | [`9ca26d2fae06e0396119489f6084077424a6425c`](https://github.com/CurrentTi1024/secure-3d-render-api/commit/9ca26d2fae06e0396119489f6084077424a6425c) · [CI 52363517402](https://github.com/CurrentTi1024/secure-3d-render-api/actions/runs/52363517402) | **253/253，零 fail/error/skip**；35/35 前置 fixture；本地另 548 pass、12 因無 MinIO/Render fixture skip，不當成完整實機。 |
| Final Frontend | [`511329d347a99317ece3f5c1972bbf0d2131d91c`](https://github.com/CurrentTi1024/secure-3d-render-frontend/commit/511329d347a99317ece3f5c1972bbf0d2131d91c) · [CI 52360579561](https://github.com/CurrentTi1024/secure-3d-render-frontend/actions/runs/52360579561) | **CI SUCCESS**；95/95、build、browser 契約/guide/visual/role、大型場景互動及 Docker gateway。 |
| Final Render | [`21a04de37eeb0417bad1884d5374f48ec0c7e327`](https://github.com/CurrentTi1024/secure-3d-render/commit/21a04de37eeb0417bad1884d5374f48ec0c7e327) · [CI 52358408867](https://github.com/CurrentTi1024/secure-3d-render/actions/runs/52358408867) | **CI SUCCESS**；387 native、Docker smoke、5/5 1CPU/2GiB surface-cut tests。 |
| 真 OAuth2/Dex + Browser + API + PG + MinIO + Worker + CPU Render（外部 AI synthetic fixtures） | [CI 52363517402](https://github.com/CurrentTi1024/secure-3d-render-api/actions/runs/52363517402) · [artifact 18080066630](https://github.com/CurrentTi1024/secure-3d-render-api/actions/runs/52363517402/artifacts/18080066630) | **24/24 phases、363 browser requests、0 errors、0 raw model/source leaks**；31 PNG 截圖 + `report.json`，同版本 pins。 |
| 公司 Image2CAD/SAM3/SAM3D/Text2CAD/SSO/K8s | 未提供正式網路/素材 | 外部阻塞，不能稱生產部署已驗；多圖預設 OFF；公司原始失敗模型、真實多人併發、最終容量與輸出品質需公司驗收。 |

現場實際 screenshot 例證（artifact 中可直接查看）：`assembly-rotation.png`、`selection-layer-during-drag.png`、`real-measure-and-hover-visible.png`、`real-ellipse-cut-preview.png`、`real-irregular-polygon-cut-preview.png`、`real-surface-cut-preview.png`、`real-urdf-forward-kinematics.png`、`real-readonly-workbench.png`、`real-super-admin-role-management.png`、`real-multi-team-active.png`、`real-ineligible-standalone.png`、`real-text-prompt-confirmation.png`、`video-actual-masked-playback.png`、`multi-photo-carousel-scroll.png`、`library-member-iso.png`。所有身份與 asset 為隔離 fixture；不是公司真實資料。抽查實際旋轉／量測／不規則裁切／管理員截圖確認 CJK、模型顯示、控制、距離及角色對齊；短距離標籤可覆蓋部分極短線段，不等於模型消失。

先前舊 oracle 失敗紀錄保留於 run `52356244232`（旋轉遮擋）及 `52360795449`（Text 合併 response 期望）；已修 fixture 並用上述同版本實測全通過。此文件變更為記錄證據，不改產品 code／schema／provider 契約；main 合併由整合負責人操作並確認 ancestry/main CI，不能用歷史綠燈直接宣告正式公司上線。

> 12/29 後續配置調整：多圖上限 16 張，DB 0018 及契約同步；本表上述 2–8 張與 0017 記錄是原發布證據，不能誤作 16 張驗收。

16 張後續局部實測（Dot Linux／隔離 PG16、合成 Provider）：77 passed、6 S3 cases skipped（本機無 MinIO），包含 16 張 HTTP 上傳、17 張拒絕、100 MiB 邊界和溢出 1 byte、DB 8→16/4 保留、DB constraint、16 張來源保留及 retry/GC。兩份 OpenAPI contract scripts 與 Ruff 通過。完整 MinIO／遠端 CI 仍須驗證；真正 SAM3D 多視角能力仍需模型端確認。

## 08:21 來源留存／正式影片輸入 — 新增驗收矩陣

上列歷史版本 CI 不證明新的 video wire、mask 資產保存、清理與 TTL 已驗收。以下為新 release 必驗條件，待最新測試記錄附證據，不預先宣告全部通過。

| 面向 | 檢查與期待 |
|---|---|
| 影片 wire | 實際 frame JPEG/PNG 16組、PTS/順序/尺寸/SHA/二值非空 mask；同 bytes 不同 PTS 可接受；15/17張、錯序、錯 digest、超2MiB、超 aggregate、非 RGB、超96MiB 回應、假圖或只傳 MP4 均拒絕；正式來源 ZIP/selection 無原片。 |
| Provider UX／中斷 | 四路由跨 Pod；提取／傳播／預覽均只在同一60min expiry；BUSY 三次退避；過期在途、late response、取消/切換、只有 masks 未有 playable preview、insufficient、編碼/儲存失敗、全部取得後到期仍提交；真正 masked MP4 播放核對。 |
| Job 與 PG/MinIO | 未提交無 PG/MinIO 工作台草稿；完整 submit 只建立既有 Job/文件 key，關頁不取消；exact source pairs 在 verified pending_review 同 transaction 發布；候選失敗、重送、並發、GC/回調 race 不發布半件。 |
| 資產和 GC | 單圖、16 多圖、影片16幀、Text 最終 prompt；原圖+final masks 真實 bytes/descriptor；未決定 pending_review 長期保留（不自動廢棄），正式採用/覆寫/軟刪來源不變；明確廢棄/失敗/過期 input 既有精確日級 GC，舊 maskless descriptor 可讀、無原片或全時序 mask/PromptCheck 對話。 |
| 版本與權限 | 精確 scope/角色/來源所有者；前端看不到私有 object keys；舊 MP4 queued/retry 阻斷，歷史可讀；DBA 業務限制更新；公司 provider 實際 SAM3D 16 幀能力、跨 Pod、原片 decode/PTS/VFR、proxy 上限、GPU/CPU/RAM/MinIO 壓測是發布 gate。 |

三輪設計審查已記錄於 Image2CAD_API_v2.4.review.md；不等同公司實際模型服務驗收。

後續本機實測：對應新影片／配對留存契約的隔離 PostgreSQL 針對性 36 通過（6 實體 MinIO 案例本機未提供 S3，未列為通過）；擴展回歸 51 通過、1 基礎環境 skip、6 S3 未選。OpenAPI 校驗 13 POST／44 schemas／48 examples／37 negative；平台 37 public POST／private callback／two private GET parity；文件 16 組實際 RGB 圖 + binary mask decode/PTS/SHA 配對通過。前端 pin 103724fc9b69d1b58ae992f977924daea9447cc2：97 單元全通過、TypeScript/Prettier/build；實際 Chromium 16 圖提交/17 拒絕、影片新 frame-only multipart、expiry active/warning/expired/ready 各狀態與對比度/無溢出、BUSY；競賽四階段 18/18 動態操作、舊 V2 工業機台/手臂、頂部分層與 emoji、桌機/390px、子路徑、角色隔離、無真實 business API 或模型下載。遠端完整 PG/MinIO/Render/SSO gate 由本次 CI 產生，不以舊 artifact 代替；公司真實 Provider 仍必須聯調。
