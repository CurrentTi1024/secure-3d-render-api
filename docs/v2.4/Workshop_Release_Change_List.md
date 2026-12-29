# Robotic Workshop V2.4｜公司聯調修正清單

範圍：2026-12-25 晚間公司聯調回報至 2026-12-26 19:02 之設計與修正。三個倉庫延續同一 fix/workshop-company-regressions 分支，唯一現行 API 設計為 V2.4；此文件為跨倉變更索引，不另造接口規格。實作規格以 Image2CAD、Text2CAD、Render、Platform 四份現行 MD/OpenAPI，PG 以 Alembic migration 及架構 ERD 為準。代碼識別碼與歷史測試僅用於定位，不代表後續 HEAD 已自動通過同一測試。

**驗收邊界：**本機隔離 PG／MinIO、真正 Render 服務、Chromium 及官方 OAuth2 Proxy＋Dex 合成身分可驗證實際跨服務流程，但不能替代公司 OAuth2、上游 Image2CAD/Text2CAD、正式名單、Vault/Secret、MinIO IAM/TLS、K8s 負載及實際問題模型的聯調。本次未修改公司 Proxy，也不把任何示意或合成結果當正式模型效果。

## 1. 公司聯調九件問題及延伸修正

| ID | 公司回報／風險 | 本版設計或修正 | 影響倉庫 | 驗證／追蹤 |
|---|---|---|---|---|
| C01 | Segment points 被上游拒絕，要求 str | multipart points 以 JSON 字串傳送，不用 Blob、filename 或錯誤 JSON body；沿用原圖及完整正負點，保持既有接口 | FE/API fixture | 12/25 Browser Verification；FE 2514e53 |
| C02 | 3D 編輯器偏離 V2 原型，工具操作不順 | 恢復 V2 左右側面板、工具 rail、view cube、緊湊屬性、控制間距；保留真實 server PNG/canvas 和選擇、平移、旋轉、關節操作 | FE | 3179f8a、11d05d1、025864b、237c48c；以實際瀏覽器狀態檢查，不只單張原型 |
| C03 | 模型庫貼邊預覽消失 | 模型項旁非阻塞預覽，保留切換視角及加入場景操作；避免遮擋畫布和右側屬性 | FE | 3179f8a；實際編輯器 gestures/visual gate |
| C04 | GLB 量測 hover 時模型消失 | 保留已顯示畫面、工具模式和相機交互序列；量測/選中不應清掉受保護模型圖；前後請求避免舊 frame 回填 | FE/API/Render | 12/25 編輯器真實流程；需實際公司問題 GLB 回歸，不可由合成資產推定全數解決 |
| C05 | GLB 改尺寸 save 報類型不支援、busy | 校正 pose/尺寸序列，合法尺寸覆寫；明確 native derived export 限制時保留原 source 和邏輯比例；非預期錯誤不假成功。私網前景 busy 有界重試、防重；UI 保留草稿，提示稍後重試 | API/FE/Render | API b75e7dc、FE 04f093a/4e66fe1/2827da0；12/25 saveCapacityFollowup |
| C06 | 任務中心搜尋／類型換行，七視角底部過黏 | 狀態、搜尋和來源分段符合緊湊布局；共用預覽對話框確保底部間距與完整操作；多視角放大／切換 | FE | acfc023、7d4d62f；實際 dialog settle 後量測布局 |
| C07 | Robot Library 渲染馬賽克、手臂看似斷開 | 提升離線目錄七視角品質；高解析超取樣後輸出 768×540，保留工作區 512×360；不猜測改 URDF 一般座標。DAE 材質修正見 R09 | Render/API | Render 9d6e4e5、catalog-seven-view-quality-20261225.md；公司原問題包尚未取得 |
| C08 | 分割預覽按鈕不常駐，未取名灰色而無提示 | 分割操作區顯示清楚主次，提交名前明確提示；按 workspace 查名稱衝突且後端原子防重，避免重試同 requestId 被晚到的名稱衝突誤拒 | FE/API | 12/25 Browser Verification、660e193；PG 同 requestId 競態重現、修復及不同 ID 同名拒絕 |
| C09 | Text to CAD 提交按鈕貼住描述欄 | 改善表單 spacing 與主要按鈕，後續由多輪需求引導取代單次品質檢查，不以臨時彈窗阻斷流程 | FE/API | acfc023、24e7f33；多輪實際 OAuth browser flow |

## 2. 核心服務契約、認證與資料政策

| ID | 需求／決定 | 現行行為 | 影響倉庫 | 驗證／追蹤 |
|---|---|---|---|---|
| A01 | Text2CAD 不只是單次品質檢查 | 私有 PromptCheck 仍同 POST 路徑，JSON 原生 messages array、requestId、locale；模型服務無對話儲存責任。feedback 為 Markdown string、stage=question/confirm/passed + passed bool；不轉 JSON string | API/FE | 79474e0、24e7f33、Text2CAD_API_v2.4.md |
| A02 | 多輪問答、單／多選、自由輸入與確認 | 左側原描述區接續問答；初始輸入範例仍可用；Markdown single/multi fenced 選項 A/B/C，無法辨識保持安全文本；非選項直接輸入框；最後確認 Y/N、否可補充內容，與選項文案獨立；可回覆完整自訂內容。右側不憑 feedback 猜測額外需求結構 | FE/API | 實際 single/multi/custom、confirm/adjust/Y；保留取消草稿、忽略過時回覆測試 c2b5991 |
| A03 | 防繞過最終確認／重送 | 0009_prompt_check_conversations 保存24h短期可信摘要、已用 request IDs 及最近回覆；每輪完整歷史後端驗證，只有可信 confirm+Y+passed 才原子建立 URDF Job，無需上游連 PG。不能信前端自行宣告 passed；過期需重開，已受理精確重放仍有持久收據 | API | 79474e0、be86868；PromptCheck_Auth_Integration_20261226.json，實際 300 秒超時及錯誤路徑證據 |
| A04 | 18 語系及等待期間 | 18 個 locale 與同語系回饋；靜態 UI 使用 i18n；等待可見機器人動畫與提示，預設 PromptCheck API 300s，gateway/frontend 預算較大且可配置；不因逾時自動放行 | FE/API | Text2CAD_API_v2.4、18 locale schema；12/26 OAuth fixture |
| A05 | 七視角固定與最終來源 | Image2CAD GLB、Text2CAD 新任務 URDF ZIP、六正視角＋iso；使用者查看後再儲存/廢棄；網頁只看受保護 PNG/metadata，不下載模型。異步 generation callback 與現有 PG job permits 不因 UI 修改而改變 | API/FE/Render | 四份 V2.4 契約；實際 Text URDF、Image GLB、Video mask/callback/七視角流程 |
| A06 | 內部 Key 精簡 | 私網共用 WORKSHOP_INTERNAL_API_KEY（開發 test-internal）；五個 A 路由（2026-12-29 無狀態影片精簡）獨立公開 IMAGE_CAD_BROWSER_API_KEY（開發 test-browser）。正式兩值不同、32–512 URL-safe ASCII，Vault/secret 注入；兩者不得互換，私網 key 不進瀏覽器。Callback 另明示 X-Provider-Source 並檢查 PG source、dispatch、execution fencing；共用 key 不識別獨立 peer | API/FE/Render | API bbc15c2、FE 99c97a9、Render 1e6567f；兩 key 設定及錯誤路由測試 |
| A07 | 不改公司 Proxy，不增加 A relay | OAuth2 Proxy 已登入同源 Cookie；A 六條分割/影片路徑直連 Image2CAD，用公開 A-only key；C 由代理注入官方 Bearer，API 仍驗證。圖片 A 忽略代理傳入 Cookie/Authorization；視頻 A 驗證代理注入簽署 token 並核對 owner，兩者均不記錄/轉傳；私有 execute/callback/render 拒絕瀏覽器身分。Web 僅靜態資源。無手動 token 登入 | FE/API | 官方 OAuth2 Proxy＋Dex 簽章及實際 ordinary response probe、private route deny、瀏覽器無手動 token；公司代理仍需聯調 |
| A08 | 使用者資料跟著 response 更新 | 集中 Axios 讀取可配置 NT、姓名、使用者 ID、部門標頭；存在且有效時更新記憶體顯示，缺失保留；NT 不符已驗證 actor 時取消舊 scope、重新查 access/context；不從 Header 授予角色或隊伍，不保存 bearer。官方標準 X-Auth-Request-User 在 Dex 實測為 opaque subject，不可當 NT；公司名稱待確認 | FE/API | FE 5fcfc64/92ab728；actual OAuth headers，Platform 1.2.1 |
| A09 | 公司名單與 Team 隔離 | 官方驗證 NT、Admin、可選姓名，PG active roster 為唯一隊伍成員權威；舊 team_ids/default 欄位忽略。離線 JSON CLI 乾跑、expect-count 75、--apply 全批原子；無 HTTP 匯入，不新增表，未列隊伍不自動停用 | API | ad3b527、Official_Roster_Import.md；實際 PG 匯入及撤權邊界 |
| A10 | 初始隊伍、資格與切換 | 多隊預設本人第一個 active team（官方 ID C 排序），無資格普通成員只有 context、獨立「目前無參賽資格」頁，直接 API/深連結拒絕。Admin 無本人隊伍預設首個可讀外隊，必須明確選擇該隊才可寫入；Admin 不得代隊報名。左下角緊湊下拉目前隊綠色勾選、可搜尋/捲動，Admin badge 緊鄰名稱 | API/FE | API 3a0231f、FE f251bb6/f5ecd1c/a232938；真 OAuth sessions |
| A11 | 全站／隊伍唯讀與 Admin 最終修正 | 0010 加 team_workspaces.read_only 及 common_configs(workshop_policy/read_only)；普通參賽者有效 OR，已參賽淘汰保留 active 並唯讀。0011_admin_readonly_bypass 是最終規則：已驗證且當前 grant 有效的 Admin 不受全站／隊伍唯讀限制；仍需明確外隊選擇，不能代隊提交；自己所屬隊伍才有提交權。歷史初版「Admin 也凍結」已被取代 | API/FE | 86f3d28、migration 0011；最新 signed readonly/library-admin 修正版；早期 0010 證據僅歷史 |
| A12 | 凍結期間任務／瀏覽 | 普通使用者未 admission queue 暫停，已授權 callback/核驗完成；解除恢復。凍結時 Admin 新任務帶原本地角色 create_time，原角色世代失效後不能藉重新授權繞過。七視角已儲存/待驗收可看；open/frame/save 須目前 canEdit，普通凍結與隱式外隊 Admin 拒絕 live editor；裁切 capability=false。A 直連仍僅 proxy 登入、無 PG，不能持久建立 Job | API/FE/Render | efea8b3、008e132、86f3d28；唯讀/可寫實際正反向驗收 |
| A13 | 參賽提交責任 | 工作台顯示通用「參賽提交」，不自行建立競賽階段或截止時間表；目前隊伍權限由 context 提供，官網是報名/截止時間權威，需在外部提交端獨立驗證 | FE/API | Platform API、唯讀政策；官網實接口待聯調 |
| A14 | 部署與環境 | 正式只採既有公司 OAuth、外部 PG/MinIO、private API/Render、可配置 host/timeout/pool，不啟用本機模擬身份。隔離測試可用一條 python tests/compose/oauth2/start.py 啟動官方代理/Dex；base local compose 非瀏覽器登入入口。額外開發 hot-reload／overlay 只是討論方案，未正式要求實作，不納入現行交付 | API/FE/Render | f1feddc、現行 Compose guide；實際本機/公司資源差異須正式驗收 |
| A15 | 保持唯一路由／錯誤規格 | 現行 V2.4 canonical POST、code/message/data、Axios HTTP error vs business warning；raw 僅相應 PNG/內部 binary。公開精確 route allowlist，無 wildcard／私網 Key 或原始模型洩漏。過時單次 PromptCheck/手動 browser token/早期 admin freeze 歷史保留在 Git | 三倉 | 各 OpenAPI 和 verifiers；最新平台 18 POST /39 schema 範圍 |

## 3. Robot Library 管理、檢索及顯示品質

| ID | 需求／決定 | 現行行為 | 影響倉庫 | 驗證／追蹤 |
|---|---|---|---|---|
| R01 | Admin 模型 metadata 編輯 | POST /library/update：name/vendorId/categoryId/referenceUrl＋id、expectedRevision、requestId；同一餘下目錄列，保留原檔、七圖、發布狀態、MinIO 路徑及 assetId；同名正規化碰撞 409 | API/FE | 129dc06/eec197f；真 signed admin/普通人 forged denial |
| R02 | Admin 刪除 | POST /library/delete：revision/receipt CAS 軟刪；普通及管理目錄、preview/detail、新加入組裝均隱藏；DB/MinIO 原檔及既有 saved assembly pin 保留。垃圾桶與常用檢視操作分開、確認顯示名稱、取消安全預設 | API/FE | 129dc06、27616fa；真 native URDF save→刪→歷史 reopen，重放及 stale 409 |
| R03 | 檔案替換取消 | 12/26 17:05:52 使用者取消此功能；不新增 /library/replace、不顯示替換 UI，不以更新 API 搬動/替換物件。不執行舊檔清理設計 | 三倉 | API Docs 4b334c3 revert；後端及前端無 replacement 的回歸，以目前分支 code 為準 |
| R04 | 廠商、分類搜尋／新增 | upload/edit 使用可遠端搜尋單選及 inline 新增，已存在的正規化名稱不重複新增；NFKC、trim、空白正規化及 casefold 比較，選擇已持久 taxonomy ID；普通使用者不具新增權 | API/FE | 58a5516、f2fba8c、FE 04345ff；實際 signed 新增/重複/自動選取 |
| R05 | 上傳版面及拖放 | 上傳檔案置於 metadata 下方全寬、拖放區可用；選檔或拖放預帶無副檔名模型名稱，保留使用者手動命名；真實 32MiB 支援格式檢查、URDF 相關依賴打包、上傳後七視角。ZIP/7z 的模型卡以 URDF 語意標籤呈現，實際 storage format 仍是 glb/urdf/zip/7z，不混淆檔案格式。不得因附檔名推定內容，保留 admin 發布檢視 | FE/API/Render | 70d62b0、13aa037、FE 8a16125/eeadc90；實際 upload/dnd |
| R06 | 分類與廠商聯動獨立計數 | categories/vendor count 全符合資料集，分類套 vendors 忽略 category，廠商套 category 忽略 vendors；keyword/exclude/visibility 同 snapshot。All 為對應維度合計，不是當頁長度；vendorFacets 只正數、切 category 清除不適用 vendor、零值不偽造 | API/FE | 03b56ba、0f2b2e2、dfd00c9；真 PG 跨頁及 Admin unlisted 隔離 |
| R07 | 篩選順序、搜尋及緊湊卡片 | 分類優先、廠商次之、關鍵字最後；廠商多選可搜尋、垂直捲動，避免展開塞滿畫面；緊湊 model card、可見分類/廠商標籤、恢復 counts badges 與廠商觸發器計數，responsive 無 overflow；篩選區底部左側廠商選型參考及管理員未公開開關、右側結果數及清除篩選，右側 eye icon 檢視。檢視七視角與管理操作不影響卡片比例 | FE | 7a4e484、626d289、7ad70fb、9dc2120；signed popup 瀏覽器測試 b6ff5d0 |
| R08 | 目錄渲染及關節可用性 | 目錄真實七張圖、同一 URDF 連桿視覺與關節運動，不用 collision STL 取代 visual；保留 source semantics，抗鋸齒及較高尺寸，保護後端記憶體預算。問題原公司包未提供，不聲稱所有手臂皆完整 | Render/API | 9d6e4e5；本機 vendor ZIP 實際 contact sheet/PNG，歷史資料見 Render docs |
| R09 | DAE 顏色／紋理疑慮 | 原 URDF 明示 material 優先；新支援本地 Collada instance_material + profile_COMMON 純色 diffuse RGB，保持三角面、node/joint。拒絕外部 URI，DAE/OBJ/MTL 貼圖、透明、完整 PBR 不在本次；需貼圖推薦 visual GLB 嵌入 RGB texture，collision STL 可保留；GLB alpha、roughness/metalness 不保證 | Render | b3cce78；五個真實模型＋二個合成貼圖樣本共49張768×540七視角，材質/關節檢查；不是公司問題包驗證 |
| R10 | 公開素材及 MinIO | 原始模型／貼圖依存私有 MinIO，render 必在服務端；catalog metadata/taxonomy/可見狀態存 PG，普通 browser 不下載 GLB/URDF。管理員一般可管理共享 catalog（有效官方 grant），最終 Admin 不受全站/隊伍 readOnly 限制 | 三倉 | 檔案 role boundary、最新 signed readonly/admin；公司資料存放與網路 ACL 尚需正式驗收 |

## 4. 全站 UI/UX 原則及納入檢查

- V2 原型為視覺參照，不改好用的排版或增加無意義操作。保持 Step 01～04 原流程、清楚引導工具，非限制最多一個模型/手臂。唯讀首頁繼承正常工作台版面、工具保留視覺提示但不可觸發（可存取的原因說明，不用瀏覽器原生醜 tooltip）；可直接檢視歷史、任務、模型/組裝及 Robot Library。
- 重要按鈕（提交、分割預覽、儲存、確認）必與輸入欄保留間距，錯誤及禁用原因明確。取消不丟草稿；不要讓 UI 自行把暫時 busy 或等待當成功，所有 async stale 回覆不得覆蓋當前狀態。共用七視角元件、選中方式、卡片邊緣預覽與工具可及性維持一致。
- 可見標籤、chip、圖示、數值應有實際語義（計數不是頁長、Admin badge 不是授權）。不為一個操作增加只有一項的三點選單；不向普通使用者暴露 PG/MinIO 軟刪細節；管理員圖示分離、刪除需確認。所有詞彙採台灣繁體優先及 i18n。
- 相關提交：FE 61529e3、250ab42、9dc2120、7d4d62f、7a4e484、626d289；簽章登入、唯讀、Admin popover/filters、響應式及特定實際 UI 互動測試見 OAuth fixture README。這些是工程回歸驗證；未聘請 50/100 名真人，不能聲稱真人可用性研究已做。

## 5. 技術審查與現行文件索引

| 主題 | 現行規範 | 歷史證據／注意 |
|---|---|---|
| Image／Video | [Image2CAD API](Image2CAD_API_v2.4.md) / [OpenAPI](Image2CAD_API_v2.4.openapi.json) | Segment 字串、A route 直連、callback 識別；正式 Image2CAD 服務尚待實際聯調 |
| Text + Prompt Check | [Text2CAD API](Text2CAD_API_v2.4.md) / [OpenAPI](Text2CAD_API_v2.4.openapi.json) | 早期單次 PromptCheck 證據非現行多輪契約；上游文字／語系準確性需真服務 |
| Render／editor | [Render API](Render_Service_API_v2.4.md) / [OpenAPI](Render_Service_API_v2.4.openapi.json) | stored preview vs live editor；Render repo 材質/容量文件；native busy 受資源影響 |
| Platform | [Platform API](Workshop_Platform_API_v2.4.md) / [OpenAPI](Workshop_Platform_API_v2.4.openapi.json) | 最新 0011 Admin override、CRUD、facets；無 replacement |
| My Models & workspace DB | [Architecture & PG](Workshop_V2.4_Architecture_and_PG.md)、[ERD Mermaid](https://github.com/CurrentTi1024/secure-3d-render-api/blob/aa26f5f56ffc50f38a67a4a095d65e87556ba270/docs/v2.4/workshop-pg-v2.4-erd.mmd)、[ERD SVG](https://github.com/CurrentTi1024/secure-3d-render-api/blob/aa26f5f56ffc50f38a67a4a095d65e87556ba270/docs/v2.4/workshop-pg-v2.4-erd.svg)、[Roster](Official_Roster_Import.md) | 9 核心＋2 輔助表；migration 0009/0010/0011 按目前代碼、未改歷史 migration |
| 七 AP deployment | [Mermaid](https://github.com/CurrentTi1024/secure-3d-render-api/blob/aa26f5f56ffc50f38a67a4a095d65e87556ba270/docs/v2.4/workshop-seven-ap-architecture-v2.4.mmd)、[SVG](https://github.com/CurrentTi1024/secure-3d-render-api/blob/aa26f5f56ffc50f38a67a4a095d65e87556ba270/docs/v2.4/workshop-seven-ap-architecture-v2.4.svg)、[Compose](../../deploy/v2.4/compose.md)、[Deployment](../../deploy/v2.4/README.md) | 官方公司 Proxy 不變；隔離 OAuth fixture 僅測試 |
| 測試與追溯 | [12/25 公司回歸記錄](Company_Regression_Browser_Verification_20261225.json)、[PromptCheck/Auth](PromptCheck_Auth_Integration_20261226.json)、[12/26 Integration](Final_Integration_20261226.json)、[OAuth fixture](../../tests/compose/oauth2/README.md) | 文件中明確標示過往 commit/scope；早期 0010「Admin 被凍結」規則已被 0011 取代，不應誤作現行驗收 |

**審查發現：**技術文件曾因需求多次更動，在舊的 12/24～12/26 快照保留舊單次 PromptCheck、manual token、Admin freeze 與舊 route counts；僅歷史驗收記錄可保留。現行四份 MD/HTML/OpenAPI、PG ERD、Migration/Compose guide 應與當前程式一致。官方代理與 AI 真服務、17:05 取消 replacement、最後 Admin override、7-view 和 DAE 材質界線是本次最需留意的對齊點。

## 6. 此輪獨立審查發現及修正

| ID | 實際發現 | 修正與驗收 |
|---|---|---|
| Q01 | 廢棄結果仍呼叫瀏覽器原生 confirm，與整站對話框規格不一致 | 改共用小型彈窗、取消預設焦點、僅顯示模型名稱與取消/廢棄，處理中阻止重複；實際 Chromium 取消不送 mutation、失敗後原 requestId 再送，真實簽名 E2E 也驗證取消維持 pending_review、確認後 discarded。 |
| Q02 | Linux CI 舊案例在任務 loading shell 就量測高度，另從已隱藏的廠商舊按鈕點擊 | 只在狀態實際載入後量測；先展開現行廠商下拉再選項。兩案例重新通過，原有 626d289 CI 全綠。 |
| Q03 | 真實 ROBOTIS 關節 Home/End 瀏覽器將 ±π 序列化為 ±3.14159265358979，雖在合法範圍但未到精確端點 | 關節輸入在原有 binary64 epsilon 公差內做對稱收斂至最近原始端點；真實越界仍拒絕，內部值不任意改動。新增單元驗證 ±π／非端點與拒絕越界。實際同一 Robotis OpenManipulator-X ZIP 七圖（每張 304–546 半透明 AA 像素）、81,656 面、Home/End 精確 ±3.141592653589793、內部 3.07876080051799 已保存重開；45 canonical POST、零 JS/原始模型 leak。 |
| Q04 | 7 個實機瀏覽器測試仍用舊 Token bridge | 改為同一個 test-only official OAuth2 Proxy/Dex helper，以簽名 HttpOnly Cookie 登入；生產 Web 無手動 Token，合成測試身分不得用公司服務。特殊裁切與 delegated-admin fixture 必須明確建置，相關限制列在 E2E 證據。 |
| Q05 | README/HTML/ERD 殘留舊的 Token、Admin freeze、API 或舊 migration 結論 | 更新 canonical 文件與四份 HTML、0011 Mermaid/SVG/PNG ERD；舊實驗記錄保留作歷史，不當成現行規格。 |
| Q06 | 追加遠端 CI 同時兩管理員編輯資料發現一筆 403（預期 revision 409），此競態需明確釐清 | 角色驗證較舊的同一有效 grant 正向回覆逆序完成，被 watermark 過度拒絕。只在驗證開始嚴格晚於當前未撤銷 grant 的實際授權時間、早於最新 watermark 時允許同一 grant；不回退 watermark，撤銷／重新授權、相同時間仍拒絕。固定反向完成順序重現：競爭編輯一筆 0、一筆 409，精確重放不增加 revision；隔離 PG/MinIO/Render 累計 9/9（7+1+1），Ruff/契約驗證 PASS；ec18dbf。 |

## 7. 最終本機驗收與公司上線門檻

### 7.1 可追溯的實際驗收（2026-12-26）

- 測試環境：Windows 本機 Docker 的隔離 PG、MinIO、實際 CPU Render、官方 OAuth2 Proxy/Dex 與 Chromium。Image2CAD/Text2CAD 為契約合成 provider（非同事正式模型）。初輪 API/Render 應用 code 分別為 b6ff5d0、b3cce78；較後文檔 commit f81bf39、8cb3354 不變更 runtime。管理員競態修正版 API ec18dbf，重跑真實 signed gate 結果另列。Web 最後測試應用由 03a372a 源碼正式建置。
- API：b6ff5d0 全部 492 項隔離 CI 測試，零失敗/略過（157.30s）；另 30 項 Compose profile/isolation、契約 validators、Ruff 通過。見 [Backend release review](Backend_Release_Review.md)。
- Render：Windows native 347/347、零失敗/略過；24/24 個實際廠商 URDF ZIP，168/168 七視角 PNG（768×540 抗鋸齒），原始與渲染三角面數相同。見 [Render 審查記錄](https://github.com/CurrentTi1024/secure-3d-render/blob/fix/workshop-company-regressions/docs/verification/render-company-release-audit-20261226.md)。另 49 張專項 GLB/DAE 材質與關節圖驗證。
- FE：626d289 release base 完整 20 組 Chromium、72 單元及 build 通過，162 個（18 語系×9 路由）版面檢查通過，6A+32C path union 與 Vite gateway 通過。03a372a 新增單元後 73/73、格式、型別、正式建置通過；03a372a 最後無 HMR 中斷的 162 個語系路由檢查及桌機/手機彈窗、互動驗收亦完整 exit 0。[FE 驗收文件](https://github.com/CurrentTi1024/secure-3d-render-frontend/blob/fix/workshop-company-regressions/docs/company-regression-acceptance-20261225.md)、[Lessons Learned](https://github.com/CurrentTi1024/secure-3d-render-frontend/blob/fix/workshop-company-regressions/docs/lessons-learned.md)。
- 實際簽名 E2E：626d289 官方登入/路徑 13、Library/CRUD/聯動 12、隊伍與全域唯讀／Admin 5 階段全部通過、測試旗標恢復；03a372a 最終實際 `tests/compose/acceptance.mjs` 13/13，39.779s，196 筆瀏覽器 canonical POST、0 JS 錯誤、0 原模型 leak。涵蓋 Text 六輪問答及重放、image/video mask、16 幀追蹤、七圖、關節/尺寸、組裝、瀏覽器廢棄取消再確認、失敗任務同 ID UI 重試／重放、匯入/重命名/刪除取消再確認。
- 626d289 實際 `workshop-generated-glb-editor-real` 改簽名 OAuth2 後 5/5、39 canonical POST、0 raw model/JS error：單模型相機 orbit、150mm 覆寫 revision、貼邊七圖、hover 模型保留、兩點量測 60.076mm、實際平移 [29.772, -7.656, 0] mm、兩個新 frame 無舊圖回填、組裝儲存。GLB 為契約 provider 生成之真實幾何（非公司機台）。
- 真實 OAuth2 library real 106 POST、原生 7×768×540 PNG、上傳/發布、取消發布、未公開隔離、刪除；Prompt real 14 requests，接受回應丟失、相同 requestId 重放、動畫與 reduced-motion、最終確認不重複建立。這些 signed proof 測試仍是隔離環境。
- 295/310 秒 PromptCheck：API b6ff5d0（ec18dbf 只修改 Admin grant 競態處理，不變更 PromptCheck 逾時或普通使用者規則）、最終前端 03a372a 的真正 OAuth2 瀏覽器連線、官方 proxy、API 及延遲 fixture provider，295 秒延遲於 295.549s 正常 code=0/question，310 秒延遲於 300.591s HTTP/business 504 正確截止；各僅送一次請求、沒有 Job 建立、等待提示/動畫與控制禁用維持，超時可重試。不是公司 AI 實測速度。

- 最終權限競態修正後（API `ec18dbf`、Web `03a372a`、Render `8cb3354` 同 runtime）：重新建置隔離 Docker 並依序執行四套真實 Chromium/OAuth2/PG/MinIO/Render 驗收，全部 exit 0，共 **43/43** 項：完整跨服務流程 13/13（38.586s、182 個 canonical POST、0 JS error、0 原模型洩漏），OAuth2 / 路由 / 隊伍 13/13，Robot Library 管理 / 12 資產統計矩陣 / 篩選 / 歷史組裝 12/12，唯讀與管理員 5/5。測後恢復測試專屬全域/隊伍旗標。
- 發佈 CI：Frontend `03a372a` workflow 51939635040 與 Render `8cb3354` workflow 51938663355 均 success；API `ec18dbf` workflow 51940233810 靜態、契約、Compose 驗證通過，完整 CI 460 passed / 32 failed，失敗集中在既有 RosterDB SQL 測試替身尚未支援 Q06 新增的 granted_at 欄位（包括引用該替身的裁切合約）。已同步更新替身以符合真實 PostgreSQL 欄位語義，不放寬斷言或跳過測試；runtime 不變，重新執行受影響測試及完整遠端 CI。原 `f81bf39` 偵測出 Q06 的 403/409 競態問題，已修正並在真實 PG 上獨立重現及驗證。CI 狀態以 Actions 最新結果為準。
- 本次各倉庫保持既有 `fix/workshop-company-regressions`，不合入 main；公司實際服務與原始問題檔仍須依 7.2 閘門驗證，不將 mock provider 或本機 CPU 成績宣稱為正式 PROD 驗收。

### 7.2 公司端正式發布邊界

正式發布前仍需完成：

1. 同事 Image2CAD points 字串、Text2CAD 多輪 Markdown/stage、callback 及兩個 Key 實際合同聯調，確認七視角/ISO/輸出格式和 MinIO 權限；不可用 mock 證明正式服務。
2. 公司 OAuth2 Proxy 實際同源 response headers 語義、正式 NT/Admin 角色撤銷、名單版本與 workspace 權限聯調、Vault 密鑰、HTTPS/ACL、pool/timeout、滾動部署；核對目前 0011 Alembic head。
3. 真實公司問題 GLB/URDF ZIP、材質與關節姿態、高清預覽、CPU/內存與實際 Pod 配額壓測；不要以本機 sample 支援全部材質與模型作承諾。
4. 由公司官網確認「參賽提交」跳轉及真實報名 API 會獨立驗證目前身份、隊伍與期限，工作台不另造競賽時程。


## 2026-12-29 Backend 實測與交付界限

- 0015 在真實 PostgreSQL 16.4 loopback 的隔離資料庫 fresh migration、原有 0014 回填與 10 表／123 欄驗證；不增加資料欄位。廠商目錄 15 筆預設由既有前端常數遷移，現改由 DBA 維護；普通使用者 API 只讀取啟用且安全 HTTP(S) URL。
- HTTP 實測：NT 大小寫、角色與 workspace 重驗、未發布／刪除／下載的 Admin-only 權限、七視角 ISO 第一，以及多照片 gate 與 Worker rollback，54/54 focused tests 通過。DB 既有 canonical lower CHECK、PK/GIN 維持。
- 真實 Render CPU HTTP + strict API GLB 驗證：實際 Assimp 生成 FB_ngon_encoding GLB，以及帶內嵌 PBR 貼圖的 FB_ngon_encoding GLB 均成功預覽／組裝輸出；單一模型縮放若 exact derivative 會遺失原始材質或 polygon metadata，保留原完整檔及邏輯 scale。不得將未知／損壞／不安全檔案誤當成容量問題。
- 本機完整 native archive／GLB 組裝 save／reload／原始 pin／Library 上傳路徑使用真實 PG + CPU Render，S3 protocol emulator；8/8 focused cases。原 MinIO 固定 release 已從公開原始碼成功編譯，但雲端 netlink 限制使其無法啟動，不能視為真 MinIO 驗收。實際 MinIO、Render 2GiB cgroup、完整裁切 apply 與原檔保留為 GitHub Docker 強制 gate。
- 多照片新增原始照片及對應 mask（DB count 2–8、單檔預設10MB、合計預設80MB、硬上限20MB／100MiB，預設64Mi decoded pixels）到現有 job/create；單照 wire 不變但共用 DB `image_max_mb`；影片 `video_max_mb` 預設200／`video_max_seconds` 預設180，以上皆十進位 MB，正式 API 每次重讀政策。實際 PG+ASGI 及 multipart 35/35；既有 Image2CAD provider fixture 12/12，完整新契約及 FFmpeg VFR 播放驗證。合成 SSO/Provider，不代替同事的真實生成服務聯調。
- 上線前多照片預設關閉；切換 gate 透過共同 ConfigMap，API/Worker 使用相同配置，先確認所有 Image2CAD Pod 支援 ZIP 再開啟，rollback 先停送並 drain 已授權生成。

- 最終本機 API 全套：533 passed、4 subtests、1 optional legacy demo smoke skipped，116.32s。真實隔離 PG + strict Render HTTP + S3 emulator；未假稱實際 MinIO 或有限 cgroup 裁切 apply 驗證。CI 仍必須實跑實際 MinIO、有限 cgroup Render 與七視角裁切。

## 2026-12-29 08:21 來源保留與 16 幀正式生成（最新）

- **界線更新：** 此前 2–8 張、影片 MP4 正式上傳與舊 migration／測試數字是歷史證據；當前多照 DB count=16，影片固定16組來源幀＋mask；不將原影片提交 Workbench。四支影片前置 API 保持無狀態，propagate response 新增實際 frame bytes / MIME。
- **UX 和清理：** 同一固定60min 影片暫存；未完整/未取得可播放 preview 過期重準備；資料完整後可離線於該頁續用（正式提交仍需 Workbench 網路）。切換模式確認和取消舊請求，未提交無 PG 草稿；已正式提交關頁不取消。成功 pending_review 不擅自廢棄，保留候選與來源；保存/軟刪長期保留，明確廢棄依既有90日。中間輸入於成功完整資產快照或失敗重試期過後進既有每日 GC。
- **資產來源：** 同一 source_material JSONB 保存 image/video 精確投料圖、最終 paired mask descriptors；Text 最終 prompt。原片、全時序 mask／預覽、未確認 mask、對話均不進永久資產。0018 舊資料可讀，不造 mask；新版不加表／欄位。三輪設計審查見 Image2CAD review 最新章。
- **驗收門檻：** 真實公司 provider 與 K8s/MinIO multi-pod/size/memory 未驗，不以合成 fixture、舊 release 的綠燈代替；新版本實測證據由最新 CI／驗收記錄提供。
