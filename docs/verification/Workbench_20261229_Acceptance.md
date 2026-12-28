# Robotic 3D Workbench — 全平台上線驗收矩陣

分支 `fix/workbench-20261229`｜主線合併門檻（非已上線宣告）。三倉同一分支驗收，PG head 0017（10 表／124 欄）。以下是逐項驗收規格與現有測試映射；有測試檔不代表最新版本已通過。實機是指真實 Browser／API／PostgreSQL／MinIO／CPU Render 的測試鏈路；外部 Image2CAD、Text2CAD 若用 fixture，**僅驗證契約與平台流程，不驗證 SAM3/SAM3D/Gemini 生成品質或正式公司環境**。

### 判定／證據規則

- **已驗**：本次分支精確確認測試結果，必須引用實際 run、commit、截圖或 log；**待跑**：已具測試但未取得本次執行結果；**缺證**：未有足夠真實端到端、實際操作或代表模型的證據；**外部阻塞**：公司服務、部署資源或素材未提供。測試只到 API／unit 不得標成視覺或端到端通過。
- API 路徑下表 `W/` = `/api/workbench/v1/`，`I/` = `/api/image2cad/v1/`；外部 Text 及私網 Render 以各自現行 OpenAPI 路由為準。成功 JSON `code=0`；業務錯誤 `code≠0`，PNG/MP4/下載是相應 binary，不以畫面「成功」代替回包驗證。
- `API tests/`、`FE tests/e2e/`、`Render tests/` 是三倉內路徑。涉及 DB／MinIO 驗證應獨立確認權威交易狀態、引用及物件內容，不直接對正式公司資料做 destructive 測試。

| 模組／操作（逐項點擊） | UI 預期、失敗與邊界 | API／PG／MinIO 預期 | 現有測試映射；狀態 |
|---|---|---|---|
| 登入／重整／登出、過期、未入選 | OAuth2 導向；不要求 token；未入選獨立拒絕頁；過期不得顯示前一使用者資料 | `W/access/context`; 依 OAuth 身分查 `team_workspaces`,`user_roles`，不寫資料；無 token/raw key 洩漏 | FE `workshop-session-identity`, `workshop-proxy-auth`, `workshop-real-platform`; API `test_internal_auth`, `test_workbench_dec29_http`; 真實公司 SSO 外部阻塞 |
| 多隊伍、預設／切換；管理員跨隊 | 左下角啟用光點、下拉非彈窗；切換刷新資產/任務；競態與 stale response 不得跨隊；header 顯示 NT | `W/access/context`, `asset/list`, `job/list`; team/role 每次授權，無 DB mutation；MinIO 不跨隊 | FE `workshop-workspace`, `workshop-admin-scope-real`; API `test_workbench_schema122_http`; 待跑 |
| 首頁與唯讀模式 | Step1–4 保留，高亮 Robot Library／我的模型；禁止寫按鈕 hover+toast「僅可瀏覽，無法操作」；admin 不受唯讀限制 | `W/access/context`；唯讀直接寫請求也應拒絕，無寫／無 object | FE `workshop-readonly`, `workshop-visual-parity`; API `test_workbench_schema122_http`; 待跑 |
| Admin 帳號管理／NT 搜尋 (#5) | 頭像入口；super admin 可新增／刪普通 admin；普通 admin 不管理 role；搜尋提示實際支援欄位，大小寫不敏感 | `W/role/list/create/delete`; `user_roles.nt` lower 查詢；role=admin、priority 0/1；限制超級管理員刪除；無 MinIO | FE `workshop-management`, `workshop-admin-scope-real`; API `test_workbench_dec29_http`, `test_workbench_schema_migration`; 待跑 |
| Admin 隊伍查詢／唯讀設定 | 搜 team/NT/name、成員不錯位；只查詢、設唯讀，不提供隊伍 CRUD；更新失敗還原 | `W/team/list,set-readonly`; `team_workspaces` readonly/audit，無 MinIO；競態重新授權 | FE `workshop-management`, `workshop-pg-schema`; API `test_official_roster_import`, `test_workbench_schema122_http`; 待跑 |
| Config／可調額度 | 管理員字典增改刪邊界；不暴露維運內部設定；runtime 若有管理入口需保存／錯誤確認 | `W/config/query/upsert/delete`, `runtime/query/update`; `common_configs`,`job_runtime_config` CAS/型別驗證；無 MinIO | API `test_metadata_schema122_pg`; FE `workshop-management`,`workshop-library-taxonomy`; runtime 頁面不存在則直接 API 驗證；待跑 |
| Robot Library 瀏覽、分類／廠商、搜尋／清除／多選、卡片 | 數量、tag、ISO 第一、預覽檢視 icon、長名稱與多欄不亂、空結果；未發布只 admin 可選 | `W/config/query`, `asset/list/detail/preview`; 公開只 published 且 not deleted；無寫 | FE `v24-library-visibility`, `workshop-library-taxonomy`, `v24-preview-views`; API `test_v24_iso_schema_pg`, `test_v24_metadata_contract`; 待跑 |
| Robot Library 管理員匯入／編輯／發布／刪除 (#6,#8) | 預設去副檔名、拖放區、搜尋／新廠商分類；進度；編輯僅 metadata，不替換模型；發布/未發布與刪除限制 admin；一般使用者不顯示下載 | `W/library/upload/update/visibility/delete`, `config/query/upsert`, `asset/preview`; `robot_library_assets` 狀態/audit/soft delete；MinIO 原件/七視角+依賴保留；錯誤無半套資產 | FE `v24-library-real`,`library-admin-local-preview`,`workshop-vendor-archive-real`; API `test_workbench_real_minio_pg`,`test_v24_upload_boundary`,`test_v23_native_archives_e2e`; 公司 FANUC/Kassow/UR 實際指定包缺證 |
| Robot Library 外部官網連結 (#10) | 只顯示 DBA 啟用連結、順序；無 UI CRUD；安全 URL，正常布局 | `W/config/query`; `common_configs` robot_library_link，HTTPS/HTTP 驗證；無寫 | API `test_workbench_dec29_http`; browser `dec29-browser.mjs`; 待跑 |
| 我的模型：匯入 GLB/URDF ZIP、名稱、下載／邏輯刪除 | 合法 GLB 不因 optional extension 被誤拒；壞檔、外部 URI、超限提示；名稱可正確聚焦與錯誤；軟刪隱藏；Admin 可收集下載 | `W/asset/import/list/detail/rename/delete/download`; `assets/team_assets/file_ops` + atomically published model/preview keys；軟刪不真正刪除，禁止越權存取 | FE `workshop-generated-glb-editor-real`,`workshop-real-platform`; API `test_workbench_real_minio_pg`,`test_workbench_dec29_http`,`test_v24_upload_boundary`; Render `test_glb_preview_compat`,`test_glb_save_compat`, `test_glb_material_render_1229`; 待跑 |
| 七視角卡片與 popup、切換全部視角 (#7) | ISO 第一、七張正常 spacing、各 view 按鈕切換；缺圖保留實際可用視角不造假 | `W/asset/preview`, `job/preview`; PNG 內容與實際模型，無 DB 改變；MinIO 精確 key read | FE `v24-preview-views`; API `test_v24_iso_contract`, `test_v24_iso_schema_pg`; `dec29-browser.mjs`; 待跑 |
| 3D 編輯器打開、選取、相機、常駐視角 (#2) | 3D 原版風格；相機 orbit/pan/zoom/reset；7 views 展開持續，只有球再點才合；hover 可讀；保持姿態；前後 canvas width/height 一致、無截斷 | `W/editor/open/frame`; private Render，實際 viewport／PNG，不下發原始模型；僅讀無 PG/MinIO 寫 | Browser `dec29-browser.mjs`, FE `workshop-editor`,`canvas-grid-parity`; Render `test_frame_viewport`; 待跑 |
| 3D 選取、位移、旋轉、數值/等比/非等比尺寸、撤回重做 | 選中高亮；拖曳只鬆手時要求重渲染；取消和撤銷恢復值；Robot Library 不允許縮改；數值 invalid 拒絕 | `W/editor/frame`；姿態留在前端未保存，無 PG/MinIO mutation；Render 準確輸出 | FE `workshop-scene-history`,`workshop-editor`,`workshop-generated-glb-editor-real`; `dec29-browser.mjs`; 真實每一種尺寸控制及 library resize 禁止待證 |
| 3D 量測 | 兩點距離／單位，hover 不令模型消失；離開取消清線；空白處拾取不崩潰 | `W/editor/frame` private Render picking，前端展示結果；無寫 | `dec29-browser.mjs`; Render `test_frame_viewport`; 待跑 |
| 3D URDF 關節、夾爪、混合 GLB/URDF 組裝、增刪零件 | joint slider FK、相機不變；組裝子模型可選、可增刪／nested；面數超限安全提示，不截断 | `W/editor/open/frame/save`; 保存時 `assets/team_assets/file_ops`，完整 manifest/依賴、revision CAS；MinIO 原子替換候選 | Browser `dec29-browser.mjs`; FE `workshop-nested-assembly`,`workshop-editor-capacity`,`workshop-dense-real`; Render `test_assembly`,`test_scene_budget`,`test_urdf_glb_visual`; 真實廠商夾爪+複雜組裝壓力缺證 |
| 3D 裁切 (#1)：矩形／圓橢圓／多邊形、preview/cancel/apply | 僅支援模型顯示入口；直接拖畫；深度、提示、預覽與取消不破壞 live；apply 後保存並重開；實體挖空不在本次上線範圍 | `W/editor/surface-cut-capability/source/preview/apply`, `editor/save`; preview stateless receipt，驗證 actor/team/asset/revision/TTL；正式 swap 與退休舊 keys 走 file_ops | Browser `dec29-browser.mjs`; FE `workshop-surface-prism-v2-real`; API `test_surface_cut_contract`,`test_workbench_file_ops_boundaries`; Render `test_surface_prism_v2`; 待跑 |
| 保存／名稱 (#3,#4)：尺寸或整體組裝、覆寫／重開 | 未填名稱，明確錯誤＋聚焦，非無聲禁用；重名不覆寫；busy/失敗可重試；FB_ngon/材質/貼圖與匯入通用 parser；發布確認 | `W/editor/save`; `assets` revision、actor/updated_at、file_manifest；同交易 file_ops commit，失敗 live 保留；來源 immutable | Browser `dec29-browser.mjs`; API `test_workbench_dec29_http`,`test_workbench_file_ops_boundaries`; Render `test_glb_save_compat`; 完整同時競態、所有 codec 的真頁面重開需證 |
| Image2CAD 單圖：選檔、mask 點、清空／重試、視覺預覽、提交 | DB 目前大小限制；無名/重名提示；points 編碼、分割一直可見；成功呈現真遮罩、三次 BUSY 退避；不可先建立 job | `I/image/segment`; A 無 Workbench DB/MinIO；正式 `W/job/create` 才寫 input + `generation_jobs/job_execute_log/file_ops` | FE `segmentation-sample`,`imagecad-interactive-busy`; API `test_generation_selection_multipart`,`test_multi_image_generation`,`compose/test_producer.py`; provider 外部阻塞 |
| Image2CAD 多圖 (#11)：新增／刪卡、每張獨立點與 mask、排序、確認提交 | 功能 flag off 隱藏；同一物件 2–8（DB 可調）；任一圖未成功不得送；大小、count、mask、digest 錯誤；全部確認才一筆 | 每圖 `I/image/segment`；`W/job/create` 有序 repeated file+views；原始 ZIP+SHA、selection；一 job，一 attempt，GC normal | Browser `dec29-browser.mjs`, FE `workshop-multi-image`; API `test_multi_image_generation`; 實際 SAM3D 多圖能力外部阻塞，預設 OFF |
| Video2CAD (#9) 上傳／取幀／分割／傳播／帶 mask 播放確認 | 先檢查 live DB MB/秒；分割與傳播兩按鈕；播放真 MP4 後可生成；tracking loss/canGenerate false 不送、BUSY 3次、過期重選；Pod 無狀態 | `I/video/upload,segment,propagate,preview`; 無 PG session；provider shared private MinIO 60min、原始 PTS；正式 `W/job/create` 一筆、既有 16 PNG masks | Browser `dec29-browser.mjs`; API synthetic `compose/test_producer.py`; FE `video-prompts`；公司多 Pod/SAM3 與正式 MinIO 外部阻塞 |
| Text2CAD：範例、問答、單多選／自由文字、確認 Y/N、重新開始、超時 | Markdown 安全渲染；左側引導、右側保留原功能；動畫持續、不要刷新；pass true 才可送；5min configurable；失敗重試，無對話 PG | PromptCheck 現行私網 route；歷史前端組合；`W/job/text-create` 僅保存最終 prompt；Worker/callback 原契約 | FE `v24-prompt-real`,`v24-text-contract`; API `test_v24_prompt_check`,`test_v24_text_callback_source`; 供應商 LLM 外部阻塞 |
| 任務隊列：搜尋/狀態/類型、查看、輪詢、預覽、失敗重試、採納／放棄 | 狀態一致；搜索不推擠；七圖 ISO first；採納後開編輯；discard 不進資產；重試狀態明確 | `W/job/list/detail/preview/retry/decide`; job/attempt/asset 狀態交易一致；MinIO input/artifact lifecycle；不製造第二筆 job | Browser `dec29-browser.mjs`; FE `prototype-v2-task-polling`,`workshop-real-platform`; API `test_generation_schema122_pg`,`test_generated_delivery`; 待跑 |
| Worker 派送／claim/callback、超限、Busy、重啟、晚到／重送 | Queue 正確顯示 pending/running/ready/failed；不重複完成／超發，失敗可見 | `W/internal/job-callback` 私網；job_execute_log、runtime quotas、dispatch/execution identity；生成資產 MinIO 及 receipt 驗證 | API `test_generation_schema122_pg`,`test_v24_callback_core_unit`,`test_workbench_worker_health`,`test_workbench_dec29_http`; 真實公司 provider 外部阻塞 |
| 來源保留（0017）與 GC | 採納/改名/編輯/剪裁/邏輯刪除後來源不變；廢棄才按 retention 清理；不曝原始 keys | `assets.source_material`, file_ops GC fence；最終 prompt 或原始照片 asset-owned ordered descriptors，視頻/mask 無長期資料；GC 保護 model/source 及仍引用鍵 | API `test_asset_source_provenance_pg`,`test_workbench_real_minio_pg`; 真實 MinIO 及完整重開瀏覽仍待最新結果 |
| 部署、liveness/readiness、認證、日誌、內網路由 | 未就緒不路由，失敗可排查；無 NGINX API 重轉發；瀏覽器不能直達私網 callback／Render | `/health/live`, `/health/ready`; readiness PG/schema、依賴；OAuth2 upstream + x-api-key；console log 無 sensitive object URLs | API `test_compose_deployment`,`test_workbench_health_probes`, `test_workbench_worker_health`; FE `gateway-compose`, `gateway-vite`; 實際公司 Kubernetes 外部阻塞 |

### 20 次 review 記錄（每輪須有實際發現／修正／回歸證據）

| # | Review 主題 | 本輪結果／證據 |
|--:|---|---|
| 1 | 要求逐條追溯（#1–#11＋新增功能） | 矩陣已對應；需比對本次三倉 commit |
| 2 | 版本一致及 37 公開 API／私網／Provider contract | 待最新 verifier/run |
| 3 | Schema 0017、欄位約束、migration、ERD | 待 PG migration/run |
| 4 | OAuth2 身分、logout/session refresh、無資格 | 待 Browser/run |
| 5 | Team isolation、admin、readonly、NT | 待 Browser+PG/run |
| 6 | Media limits／DBA 配置與異常 fail closed | 待精確 DB+Browser/run |
| 7 | Robot Library 搜尋、卡片、ISO、多廠商 | 待視覺/廠商素材 |
| 8 | Admin library upload/edit/publish/delete/download | 待 Browser+PG+MinIO/run |
| 9 | GLB/URDF parser/codec/材質與真實渲染 | 待 Render+representative corpus/run |
| 10 | 畫布 camera、viewport、取景與高 DPI | 待實際渲染/截圖 |
| 11 | Editor選取／位移／旋轉／縮放／撤回／關節 | 待逐按鈕真實操作 |
| 12 | 量測、hover、遮擋／空擊 | 待真實互動 |
| 13 | 裁切所有形狀／preview/cancel/apply | 待真實引擎／保存重開 |
| 14 | 名稱、重名、保存 CAS、失敗恢復 | 待並發與錯誤注入 |
| 15 | 單圖/多圖 Segmentation、busy、record | 待 Browser+synthetic provider；真實模型外部阻塞 |
| 16 | 影片 stateless、MP4、跨 Pod、TTL | 待 synthetic／真實 provider 外部阻塞 |
| 17 | Text PromptCheck 問答、等待動畫、pass gate | 待 Browser+fixture；LLM 外部阻塞 |
| 18 | Queue、Worker、callback、dispatch retry | 待 PG/MinIO 真實回歸 |
| 19 | 來源 immutable／保存與 GC／異常中斷 | 待 source provenance 測試與真實 object evidence |
| 20 | 全頁與彈窗視覺/鍵鼠驗收、端到端、版本/CI 發佈 gate | 待截圖人工檢視與三倉最新 CI；未達不得合 main |

### 最終執行清單（由整合負責人填寫，不用舊測試替代）

| Evidence | Exact revision/run | 結果／未完成 |
|---|---|---|
| API/PG/MinIO suite | `c49c5817` CI `52356244232`；0017 後待最終 | 前版 242/242 真 PG/MinIO/Render 無 skip；0017 真 PG 全套 548 pass、12 因缺真 MinIO/Render 環境 skip，加跑 0016→0017 回填及 JSON 約束通過；最新真 MinIO/release 待驗 |
| FE unit/build、完整 interactive Browser | 95 synthetic-browser checks 初步綠燈；commit/run 待確認 | 不能替代真實完整整合 |
| Render unit、實際模型與渲染 | 待填 | 待最新結果 |
| 真實 OAuth2+API+PG+MinIO+Render+Worker（兩外部生成 fixture） | `a0d50` CI `52350169317` | 歷史 232/232 + 11 個真 Chromium 階段；`c49c5817` CI `52356244232` 真 Browser 通過三種生成、七視角、視角選擇、平移旋轉相機、縮放、FB_ngon 組裝；組裝小件完全被大立方體遮擋，複合 PNG 不變被嚴格 assertion 擋下，實證已確認遮擋而非 renderer stale；新 fixture 將小件移到 X260 再測實際 PNG/layer；最新 0017 待驗；與公司真正端到端分開標記 |
| 實際公司 Image2CAD、SAM3/SAM3D 和 Text2CAD | 不具備正式環境 | 外部阻塞；多圖預設 OFF |
| 最終 GitHub 三倉 CI/merge ancestry | 待填 | 必須確認同一 branch/head 無過時 contract |

### API 九項獨立審查與已修正發現（最新整合 gate 待驗）

1. **資料庫／migration:** 0017 單欄 tagged snapshot，124 欄 schema readiness，欄位 COMMENT 與 JSON 約束。真 PG migration 0016→0017 已證實 text 回填、manual NULL、錯誤型別/路徑/bytes拒絕；補足測試歷史資產 team link，未放寬 DB owner invariant。
2. **授權:** NT lower-case canonical，team/readonly/角色鎖；普通使用者 raw 模型下載後端禁止，browser audit 查 model MIME、MinIO key、source_material 及 signed URL。最新 live harness 新增無資格／多隊／唯讀／admin／superadmin。
3. **名稱／冪等:** 全顯示名 NFKC/casefold/空白規則；保留 prefix 與 advisory lock。真 PG 同時提交大小寫/全形差異只建立一個 queued staging asset；同名 import 在 Render 前被409，無第二資產。
4. **Worker:** Dispatch/lease/execute gate 及 callback replay 與 stale claim；已關閉 multi provider 功能仍允許既有已執行工作 reconcile，等待的 multi 不阻塞單圖。Source copy 409 ownership changed 可重試，不提交 partial asset。
5. **PG/MinIO source:** 每個原圖先以 op candidate exact key 登記，stream verified spool 保留原始 bytes；原圖與 asset.pending_review/job.succeeded/file_ops commit 一 transaction。真 PG+memory adapter 已測第二張寫失敗後重新驗證、不重複發布；真 MinIO 5 項必跑測試納入 release。
6. **GC:** 成功 job input 依既有日程與 grace 收回；保存／剪裁／覆蓋／soft-delete source 不變；discard 原 source_asset exact keys 註冊，owner source keys 仍有引用不得刪。真 PG 測 abandoned/recovered source 及 discard GC。
7. **外部 API:** Image2CAD 13 POST/stateless video 4 routes、JPEG/PNG multi 包與原 callback wire；Text final generation 固定 URDF，不改 Provider spec；contract verifier 確認 platform 37 POST/private callback，跨 FE routes 一致。
8. **Live policy:** MB 十進、動態 DB policy 快照及 submit 重新核實，video FFprobe duration；之前真 Chromium 證明 DB 配置 lower limit 在 Provider API 前拒絕。
9. **整合 Browser:** 前版真正 PG/MinIO/Render/OAuth2 242/242 backend 與多個可視流程成功；發現旋轉小件遮擋 fixture，已改可視分離後仍驗 PNG + layer hashes。新增 Text 6 turn、retry/discard、rename/soft-delete、角色 UI/PG 和 source hashes；最新版真 CI 未完成不得標全綠。

- `bfb74a6` CI `52360795449`：API real PG+MinIO+Render **253/253，無 skip**。實際 Browser 單張／多張／影片、來源 SHA／影片 NULL、carousels、七視角、相機平移旋轉縮放全部通過；新增 Text oracle 沿用過時的合併 `passed/jobId` 期望，現行 V2.4 正確為 checker passed 及另一筆 final prompt submit。已修驗收同時觀察兩筆 HTTP（確認 prompt 一致、無 history、只建立一個 Job），不修改產品或 Provider。最新重跑待驗。
