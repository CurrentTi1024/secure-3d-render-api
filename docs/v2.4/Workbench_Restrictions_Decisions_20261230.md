# Robotic 3D Workbench｜限制決議與整改追蹤（2026-12-30）

Owner 要求：十輪審查每項風險與收益後才實作。以下以 73 項元件/協議審查編號追蹤；「保留」不等於新增限制，沒有證據不任意提高上限，物理安全邊界不因 UI 改善取消。實作驗收及尚需同事配合事項見本文件末尾。

## 決策門檻（所有專案）
新增/縮緊限制須在實施前向 Owner 明示所在層、受影響完整場景、數值/配置位置、實證收益、正常功能中斷風險、替代方案與回退；未經確認不得默默加上任意業務上限。以內容和實際能力驗證代替無收益形式限制，維持完整安全與一致性。

## 十輪審查面向
| 輪次 | 核心問題 | 決策改善 |
|---|---|---|
| 1｜業務必要性 | 限制與真實目標是否因果相關？ | 固定七視角像素不是展示正確性；取消。 |
| 2｜格式相容 | 相同合法輸出是否在 import/verify/save 遭不同待遇？ | 移除生成專屬狹窄白名單，原始模型/附件完整保留。 |
| 3｜安全 | 是否為身份、越權、路徑、資料污染防護？ | 保留 fence、SHA、XXE/SSRF、Zip Slip 等安全契約。 |
| 4｜資源 | 是否有已存在、能驗證的記憶體/解碼/並發預算？ | 物理預算一致；去除重複的更小業務界線。 |
| 5｜運行策略 | 是否需要 DBA 無重啟調整？ | 現有 common_configs 新 key，claim 已執行任務快照不變。 |
| 6｜生命週期與並發 | DB 調值、晚回呼、重試是否破壞既有許可？ | 維持不可復活、獨立 attempt、有限對帳、精確清理。 |
| 7｜真實使用流程 | 每個點擊是否是使用者需要做的決策？ | 影片自動 upload、常駐播放、暫停定位直接標註。 |
| 8｜錯誤可恢復 | 誤點、切換、重試或時間軸變動是否丟資料？ | 單圖/多圖/影片分離 undo/redo/擦除，保留草稿與舊回應隔離。 |
| 9｜跨 AP 相容與發版 | 與同事服務的額度與物理 deadline 是否真的一致？ | 不宣稱外部已改；64 點、16組、互動期限需對方實證，DB不可能直接調遠端容器。 |
| 10｜實際驗收 | 代碼、文件、schema、UI、實際測試是否一致？ | 每項決議附測試/阻塞，不用舊 CI 假冒本輪通過；跨服務協議與安全回歸先於主分支。 |

## 逐項決議（73 項）

### 生成驗收

| ID | 現況 | 風險 / 收益 | 最終決議 | 狀態 |
|---|---|---|---|---|
| V01 | 生成七視角 PNG **512×360**；`protected_png.py:44–67` | 無核心收益，合法不同尺寸就整單 DELIVERY_INVALID | 取消精確寬高；512×360 只作建議。 | 已整改 |
| V02 | 只接受 8-bit RGB/RGBA，同檔驗證器 | PNG 灰階、索引色、其他可解碼合法模式遭拒 | 取消色彩白名單；安全靜態 PNG 真實解碼。 | 已整改 |
| V03 | 全透明 RGBA 判錯；同檔 60–65 | 可提示空圖；一角度異常不代表 3D 真檔損壞 | 保留七視角可見要求；透明單圖修復流程另禁擅加狀態。避免把空白視角當成功。 | 維持現況／待實測再議 |
| V04 | 單張 PNG 8 MiB，CRC/IEND、無尾隨內容、非 APNG、完整 decode；`protected_png.py:11–41`、`receipt_worker.py:492` | 防畸形與解碼炸彈，收益實質；單有壓縮 bytes 仍不足保護解壓記憶體 | 保留 8 MiB、完整 CRC/IEND/靜態 decode；統一既有 Gallery 每軸8192/總16,777,216像素解碼預算，避免接受後無法顯示。 | 保留安全／正確性 |
| V05 | 固定模型 + front/back/left/right/top/bottom/iso 共 8 個檔，缺件直接 fail；`receipt_worker.py:455–534` | 7 視角是已約定業務，丟失圖不能等於模型未生成 | 保留分配模型＋七視角；缺件仍 fail；獨立補圖需共同協議。 | 維持現況／待實測再議 |
| V06 | 只讀已分配 MinIO bucket/key；manifest key 唯一、實際 bytes/SHA256/ETag/MIME、禁止錯 attempt；同上、`v24_callback.py:77–154` | 防串隊伍、覆蓋、假成功、污染資產 | 保留。 | 保留安全／正確性 |
| V07 | 模型 ≤32 MiB、每圖 8 MiB、receipt ≤64 KiB；`receipt_worker.py`、`v24_generation_worker.py:288–332` | 有界 I/O／記憶體；可能拒絕合法大模型 | 保留資源安全 envelope；擴大需容量驗證。 | 保留安全／正確性 |
| V08 | ZIP 任意 member 只能 .urdf/.glb/.stl/.png/.jpg/.jpeg；`generated_delivery.py:238–245` | **非必要**，README、JSON、設定、來源、腳本等不被引用也拒絕 | 取消附件後綴白名單；保留原始 bytes。 | 已整改 |
| V09 | ZIP 中所有檔都必須恰為入口 URDF 及引用依賴；`generated_delivery.py:362–363` | **無收益**：漏作者交付資訊；與真實 Render parser 不一致 | 取消全部文件必須被引用；附件 inert 不執行。 | 已整改 |
| V10 | URDF mesh 只准 GLB／binary STL；`generated_delivery.py:341–350` | 導入支援 DAE/OBJ/PLY 等而生成驗證拒絕，造成不一致 | 生成與 Render 相容格式統一，不再固定 GLB/binary STL。 | 已整改 |
| V11 | ZIP 恰一個 .urdf；`generated_delivery.py:249–250` | 防入口歧義；不是安全理由 | 保留確定的單一主 URDF；多主入口須共同協議。 | 維持現況／待實測再議 |
| V12 | ZIP 最多256項、展開≤64MiB、URDF XML≤2MiB、紋理檔≤4MiB；`generated_delivery.py:223–245` | 防爆量；大型合法模型可能受限 | 保留物理 ZIP 預算；不用更窄的重複紋理限制。 | 維持現況／待實測再議 |
| V13 | ZIP 路徑≤255，禁止 ../逃逸、絕對路徑、重名、symlink、加密、非目前有界支援的壓縮方法；`generated_delivery.py:229–257` | 防 Zip Slip、解碼風險／任意檔案；壓縮法本身是能力邊界 | 保留路徑/ZIP safety；附件 opaque。 | 保留安全／正確性 |
| V14 | URDF 限被動 XML 標籤、4096 nodes、256 links、固定幾種 joint；`generated_delivery.py:276–325` | 防 XXE／不受支援功能；拒絕合法非渲染資訊 | 合法無害 URDF 擴展按 Render parser；不執行 plugin；關節語義仍依實際可用能力。 | 已整改 |
| V15 | GLB 驗收拒絕任何 `extensions`、sparse、targets、URI、非 triangle list、多 scene或未引用 node；`generated_delivery.py:84–198` | **嚴重重複驗證**：同一檔導入可以、AI 生成卻失敗；FB_ngon、Draco、Meshopt 等已具 Render 相容路徑 | 移除生成驗收的舊版狹窄格式白名單，保留 opaque extras/chunks；實際資源外部 URI 仍拒。Verify 不重跑 Render；原生 codec/幾何限制在使用時明確呈現。 | 已整改 |
| V16 | GLB header JSON 4MiB、1000 nodes、512 meshes、4096 views/accessors、深度64/20萬結構項、訪問器總700萬、standalone 150萬面/450萬 accessor、URDF 依賴100萬面/300萬；`generated_delivery.py:19–24,84–198` | CPU/記憶體保護，但與 Render 能力數值不同 | 生成結構驗證重用既有文件／accessor 安全預算，不再任意卡拓樸；Render 實際解析物理預算獨立，無新增 mandatory Render 依賴。 | 已整改 |
| V17 | Callback UUID4、嚴格事件/phase、錯誤 code 64、message 512 可列印；`v24_callback.py:142–150` | 身份/終態正確性高；長錯誤文案拒整個失敗回呼反而造成卡死 | 長／多行回呼文字不拒絕終態；摘要至既有512顯示預算，仍保留64KiB回呼總量、機器碼與身份。 | 已整改 |
| V18 | 生成圖 Validate 在 verify、job/preview、asset/preview 共三入口：`receipt_worker.py:527–532`、`generation_service.py:1011–1030`、`platform/metadata.py:1377–1420` | 只修驗收不修讀取會發生「成功但預覽報錯」 | 共用 validator，所有生成圖讀取入口一致。 | 已整改 |
| V19 | Robot Library 自有預覽 512×360/768×540、RGBA、≤4MiB；`robot_library_import.py:83–95` | Render 內部約定有用，但不應成為無關展示硬拒 | 放寬展示 PNG，原有 4MiB Robot Library 預覽總體預算保留。 | 已整改 |
| V20 | 管理員 ZIP export 要求全部 manifest preview、 ≤1024 件/128MiB 加總/129MiB ZIP；`platform/metadata.py:1455–1503` | Admin 收集有效原件不該因縮圖故障被阻斷 | Admin 原件匯出獨立於預覽物件遺失／完整性故障；ZIP 附 export-status.json 說明省略預覽，保留完整必要檔、權限、revision 與容量。 | 已整改 |

### 生成操作

| ID | 現況 | 風險 / 收益 | 最終決議 | 狀態 |
|---|---|---|---|---|
| G01 | 單圖及多圖每圖 64 點；`GenerateWorkshop.tsx:430`、`MultiImageWorkshop.tsx:274`、Image API 文件 / OpenAPI | 超過時前端靜默失效；無以使用者可理解的收益說明 | 本地不靜默丟點，undo/redo/erase；現行 Provider 64 wire cap 暫保留並給明確提示，需同事實測後雙端取消。 | 同事協議／部分整改 |
| G02 | 影片64個關鍵幀、每幀64點；`video-prompts.ts:4–43`、Image API | 多步標註被硬卡；大量重播提示確實增加推理工作 | 同 G01，現行 64 幀／點承諾暫保留；不自設替代數字。 | 同事協議／部分整改 |
| G03 | 至少1正點才分割、每幀正點、坐標 finite/0..1、幀 index 合法，snapshot sort/unique | 避免無目標推理、點位錯圖、狀態污染 | 保留正點、finite/normalized/PTS 唯一。 | 保留安全／正確性 |
| G04 | 單張10MB、多圖16張、影片200MB/180s；`media_policy.py:33–81` DB 已有 | 業務可調，使用者明確要求；不是固定 env | 保留 DB 現有產品限制。 | 保留安全／正確性 |
| G05 | 上述 DB 範圍單張1–20MB、影片1–200MB、1–180s、多圖2–16；硬單圖20MB、影片200MB、request250MB、selection48MiB；`generation_input.py:25–43` | 防資源/傳輸壓力；目前 DBA 無法超過硬範圍 | 保留硬 transport budget；提高需雙端容量。 | 保留安全／正確性 |
| G06 | 多圖合計100MiB；預設解碼累計67,108,864 pixels、硬128Mi pixels；單圖各邊8192且≤16,777,216 px | 像素比檔案 bytes 更影響記憶體，有效防 bomb | 保留 decode pixels＋聚合。 | 保留安全／正確性 |
| G07 | 圖片挑選 JPEG/PNG，影片 MP4/WebM；`GenerateWorkshop.tsx:57–58,331`、`generation_input.py` | 部分合法副檔名／MIME 誤標會失敗；實際解碼能力仍有限 | 以安全內容判別可識別格式；仍維持同事目前 JPEG/PNG、MP4/WebM wire。 | 同事協議／部分整改 |
| G08 | Mask 2MiB（Base64≤2,796,204）、8-bit 灰階 PNG、0/255二值、非空、尺寸等於 EXIF 校正來源；`generation_input.py:121–143,196–290`、`media.ts:106–143` | 精確像素對應是**必須**；格式和 bytes 可能拒絕合法等價遮罩 | 保留 mask 像素對齊與現行二值/容量；改格式需雙端協議。 | 同事協議／部分整改 |
| G09 | 影片真實 frameCount≤18,000、解碼總≤12B pixels、fps optional≤240、duration≤180s，PTS升序/起點0/對應影格；`media.ts:397–455`、Image API | 保護解碼及精準標註；CFR/VFR 都需映射 | 保留 PTS/frame/total pixels；不猜 FPS。 | 保留安全／正確性 |
| G10 | 影片生成正好16組、每幅RGB PNG/JPEG≤2MiB、32MiB，配對 mask同尺寸；`generation_input.py:306–394`、`media.ts:496–566,628–690` | 16組是既有同事重建契約，不是此次新增；短／低覆蓋素材可能不能生成 | 保留 16 組現行生成契約；可變數量需同事模型測試。 | 同事協議／部分整改 |
| G11 | 影片不符尺寸／PTS直接提示轉檔；`GenerateWorkshop.tsx:390–403`、`media.ts:351–372` | 正確避免錯圖，但繁瑣 | 操作精簡為自動準備、實際暫停顯示幀標記；不取消正確對齊。 | 已整改 |
| G12 | 互動 source/result 固定60min有效期；每次操作剩餘期限須足夠；Image API §影片契約 | 原片/Mask 不是長期資產，避免無限保留；硬過期會中斷 | 維持 Provider 60min 生命周期，保留倒計時及原片重新操作提示。 | 同事協議／部分整改 |
| G13 | 多圖 SHA 完全相同拒絕；`media.ts:693–740`、`generation_input.py` | 重複視角不增加資訊，但拒整次太硬 | 重複圖錯誤明確，不靜默移除；現行 Provider 同 hash 契約不可單改。 | 同事協議／部分整改 |
| G14 | `hasShape` 要求 response 無任何額外欄位，未知 reasonCode 失敗；`media.ts:144–151,496–566` | additive metadata 可能打斷使用流程 | 允許無害 additive response fields；正式請求僅投影已聲明欄位；未知 reason 通用訊息。 | 已整改 |
| G15 | PromptCheck 32k 字元、129 messages、64KiB feedback；`v24_prompt_check.py:36–103`、`text-prompt.ts`、`TextInterviewPage.tsx` | LLM context 有界必要，固定字數未必等於 token，有機會中途打斷 | 保留上游對話／feedback 現行容量界線，超時 DB；token 級新政策需實測。 | 同事協議／部分整改 |
| G16 | PromptCheck stage/feedback/pass 合約；最終 Y/pass 才生成 | 防沒確認便提交錯意圖，使用者明確要求 | 保留最終確認與無狀態前端對話。 | 保留安全／正確性 |
| G17 | Browser 二進位預覽 PNG8MiB、MP4 32MiB、JSON propagation96MiB、Admin export129MiB；`stage-http.ts:80–85,190–285,450–466` | 防浏览器記憶體耗盡；合法檔案可因容器/MIME 嚴格過度拒絕 | 保留瀏覽器/transport 有界容量。 | 保留安全／正確性 |
| G18 | POST only、canonical UUID4 idempotency、SHA、重複 JSON key/非有限值/異常 Unicode、wrong keys；`generation_input.py:62–118`、`generation_routes.py:25–54` | 避免重送重複執行、資料模糊；POST 使用者已定 | 保留身份、POST、digest及 ambiguous JSON 安全；非安全 additive metadata 按 G14。 | 保留安全／正確性 |

### Render

| ID | 現況 | 風險 / 收益 | 最終決議 | 狀態 |
|---|---|---|---|---|
| R01 | GLB/URDF/ZIP/7z 導入≤32MiB；`shared/model-names.ts`、`robot_library_import.py:33–48`、Render `main.py:130–140` | 限 CPU/內存，格式依內容比副檔名可靠 | 保留現行 32MiB 物理 envelope；不無實證增加。 | 維持現況／待實測再議 |
| R02 | Render multipart 24檔、每檔32MiB、場景 aggregate64MiB、request68MiB、options256KiB、parse30s；`main.py:130–140,244–299,335–387` | 實際分配保護，24檔與 64MiB 緊耦合 | 保留原有 native multipart/場景物理預算。 | 保留安全／正確性 |
| R03 | response frame12MiB/preview8MiB/inspect43MiB/rig8MiB/cut5MiB/derived32MiB；`main.py` | 防有界回覆，若 UI 改分辨率會撞 cap | 保留有界 response、避免多餘 native 結果。 | 保留安全／正確性 |
| R04 | GLB32MiB/header4MiB/1000nodes/512meshes/深度64/7M accessors/4.5M vertices/224MB expanded/texture4096及32M pix；`geometry/glb.py:15–22,84–110,161–175,205–310` | Native VTK 可能 OOM；硬資源限制不能無界 | 保留 native 實際 decode 物理預算。 | 保留安全／正確性 |
| R05 | Preview compat 16 buffers、8192 views/accessors、32 attributes/primitive、400k結構項/depth64；decoder28s/scene normalization35s/decoded64MiB；`geometry/preview_compat.py` | 解碼資源必要；verify/compose 又有更小 4096 | 統一 Compose 8192 與既有 compat 預算。 | 已整改 |
| R06 | FB_ngon、Draco/Meshopt、quantization、WebP、instancing、sparse、strip/fan、嵌入 URI、optional extension fallback 目前具相容能力；unknown required extension、skin/animation/morph 靜態解析不保證；`geometry/preview_compat.py` | optional 不影響 core 不應拒絕；unknown required 或動態模型真實功能不同 | 保留真實 extension 支援；unknown mandatory 不假裝可用。 | 保留安全／正確性 |
| R07 | Render ZIP 256 entries、path255、per32MiB/expand64MiB/XML2MiB；禁止 nested archive 執行/解壓、symlink、encrypted；7z 子程序384MiB/5s CPU；`geometry/urdf.py:120–180`、`sevenzip_decode.py` | 真實防炸彈、資源與路徑 | 取消安全未引用嵌套 archive 按副檔名拒絕；不遞迴解包、不執行。 | 已整改 |
| R08 | URDF 禁外部 HTTP/file URI、DTD/外部實體/xacro；`geometry/urdf.py:160–180,477–481` | 防 SSRF、XXE、任意執行 | 保留 SSRF/XXE/xacro 安全。 | 保留安全／正確性 |
| R09 | URDF 256 links、tree joints=links-1、無 cycle、joint types fixed/revolute/continuous/prismatic；axis/noncontinuous limits、mimic合法；`urdf.py:183–332` | 正向運動學正確性；額外合法 joint 類型不等同檔案損壞 | 保留圖與關節必要約束；新關節語義需確定支援。 | 維持現況／待實測再議 |
| R10 | Name ≤64 printable，但 API catalog rig name≤255/1024 links，editor ≤64/256；`urdf.py`、`robot_library_import.py:51–76`、`editor.py:273–348` | 合法長名稱／複雜機器進得去不能編輯 | 統一真實 link/joint identifier 至現有 catalog 255 字元；不改安全 alias。 | 已整改 |
| R11 | 禁 negative mesh scale，幾何有限≤1e6；`urdf.py:183–332,404–454` | 非有限值可破壞計算；負 scale 可能是正常 mirror | 允許合法鏡像負尺度，修正 handedness/winding；非有限/零尺度仍拒。 | 已整改 |
| R12 | URDF 每模型100萬面/150萬 vertices/512 parts；每 GLB8,388,608 texture pix、累計16,777,216；`urdf.py:477–565` | CPU/記憶體；真實廠商零件多 | 保留 URDF native geometry/material 預算。 | 保留安全／正確性 |
| R13 | STL/OBJ/DAE/PLY 解析 polygon4096 vertices、OBJ/DAE 50萬 position、100萬面、DAE stride≤16/index width≤32、PLY 250萬 rows；`geometry/surfaces.py:23–139` | 有界解碼/三角化；格式差異可能被嚴格拒 | 保留原有 decoder 資源預算。 | 保留安全／正確性 |
| R14 | 場景≤24 instances/rigs、≤256 joints；`protocol.py:44–147`、`StageAssemblyEditor.tsx`、`platform/editor.py:273–365` | 部分機器很多小零件；真正成本是三角面、材質、解碼與 instance | 保留場景 instance/rig 上限；需負載測試才調整一致值。 | 維持現況／待實測再議 |
| R15 | Scene exact150萬面/450萬vertices/2048 visuals；original visible300萬，display100萬/大型個體75萬，drift≤0.5%，cache24MiB；`geometry/scene_budget.py:32–40,359–391` | 保障多人並發、畫布流暢，降面不能失真 | 保留 exact/display 分離，敬重原檔與 LOD。 | 保留安全／正確性 |
| R16 | Viewport each64..1600，≤700k pixels；`protocol.py`；renderer 內部 512×360/768×540, supersample≤2.8M pixels；`renderer.py:286–299` | 保證並發及 CPU；大畫布可能拒絕／裁切 | 保留編輯畫布實際像素預算，自動縮放；與交付 PNG 不同。 | 保留安全／正確性 |
| R17 | 尺寸0.01..100000mm、position±100000mm、rotation API±360等、span≤1e7，elevation ±89.99；`platform/editor.py:273–365`、`protocol.py:44–147` | 有限、非零、相機奇異點安全有用；合法 CAD 大小外界限任意 | 保持實際相機／幾何算法域；常見範圍按現有驗收。 | 維持現況／待實測再議 |
| R18 | 組裝無重名 alias、無 cycle、parent 必須存在、joint/attachment link 匹配；`editor.py`、`protocol.py` | 防 FK 與保存錯亂 | 保留 assembly identity／拓樸正確性。 | 保留安全／正確性 |
| R19 | 量測≤2 normalized 點、同相機/場景 revision；`protocol.py` | 兩點測距是功能語義，不能用 proxy 假測 | 保留量測二點語義。 | 保留安全／正確性 |
| R20 | 裁切 GLB max100萬面、4M texture pixels、Linux actual cgroup≥2GiB、inflight1、child25s、polygon3..64點/depth0.1..40000mm、正交；`surface_edit.py:37–94,105–165,201–211`、`geometry/prism_cut.py` | 裁切 O(n²)與 native fragment 分裂成本高；算法有效性與物理資源 | 保留裁切硬 resource/algorithm gate；營運開關由 DB。 | 保留安全／正確性 |
| R21 | 裁切 preview token 5min、簽章、revision、digest、previewId長度≤16384；`platform/surface_cut.py:457`、`surface_cut_selection.py` | 防 stale/模型被換；5min 會打斷操作 | 保留 preview token 安全/revision；自動刷新需證明不重放錯模型，不新加 TTL 欄位。 | 維持現況／待實測再議 |
| R22 | Compose GLB ≤32MiB binary、≤1000 nodes、≤4096 views/accessors；`geometry/compose_glb.py:22,44–49,95–115` | import compat允許8192，export可突然失败 | 放寬 compose 的重複4096至既有8192，原有 bytes/header/decode 預算不變。 | 已整改 |
| R23 | Render worker max inflight default1/max16、native compute一條 pinned thread、compute90s/stall120s/close10s、egress2/30s；`scheduling.py:9–13,51–69`、`main.py:44–47` | 保護物理執行；API過期不等於 native 已終止 | 保留 native scheduling 物理界線，不從 DB 越權調大。 | 保留安全／正確性 |

### 其他平台

| ID | 現況 | 風險 / 收益 | 最終決議 | 狀態 |
|---|---|---|---|---|
| P01 | 取名1..128（library256），NFKC/trim、特殊字元黑名單、SINGLE-/ASSEMBLY- 前綴、同隊 active name/casefold 唯一；`model_names.py:5–20`、`metadata.py:236–257`、`shared/model-names.ts` | 名稱必填及重名是業務需求；MinIO key 不取使用者名字，路徑字元限制可能不必要 | 放寬顯示名稱合法標點；控制字元、系統前綴、唯一與安全匯出仍保留。 | 已整改 |
| P02 | Name input 有128 codepoint/256 DOM length/舊64差異；`ModelNameField.tsx:58` | 同樣名字在不同頁面限制不同 | 統一名稱規則與提示，不默默截斷。 | 已整改 |
| P03 | Catalog/job pageSize 9/18/36，page上限100k/1m，teams pageSize≤100，空 keyword 部分報錯；`metadata.py:72–183`、`generation_routes.py:195–224`、`teams.py:21–23` | 固定三值無收益；高 offset 查詢有成本 | pageSize 1..36，空搜尋不篩選；保留最大查詢容量。 | 已整改 |
| P04 | vendor IDs≤100、keyword≤128、config ASCII slug≤128/grp≤64/sort≤100k、revision<2^53；`metadata.py` | 安全與 JS 數值正確性；字典多時硬 cap 可能有問題 | 保留有界查詢與 stable keys/revision。 | 保留安全／正確性 |
| P05 | 參考 URL≤2048，http(s)且無 credentials/control/空格；`metadata.py:175,683–700` | 防 javascript: 等 XSS，不是後端下載地址 | 保留 URL security，壞單筆不整區消失。 | 保留安全／正確性 |
| P06 | API JSON 1MiB、callback64KiB、multipart250MB/model upload32MiB+256KiB、4KiB part headers、metadata8192；JSON receive20s、model upload60s；`app.py:39–48,197–305`、`v24_upload_boundary.py:12–145` | 防 DoS、半請求佔住資源；慢網正常檔可能超時 | 保留 request framing / transport / body 安全。 | 保留安全／正確性 |
| P07 | HTTP POST only/no query、same origin/Sec-Fetch、Bearer 單個≤8192、teamID ASCII≤128、NT lower 查、SSO role/team/read_only | 公司明確架構、私有幾何安全；token 過長需網關一起支援 | 保留身份/CSRF/role，SSO 真正 token 需求另測。 | 保留安全／正確性 |
| P08 | 選定隊伍 scope、資產屬權/role/revision CAS、重名、不允許 raw GLB 傳 browser、僅明確 Admin export API 無下載 UI | 使用者明確要求，防資料外洩、覆蓋及越權 | 保留 admin/隊伍/原檔安全。 | 保留安全／正確性 |
| P09 | 提交報名 flag、軟刪不 purge，清理只刪 orphan/retired/unreferenced、exact keys、保留 published/source_material；`platform/garbage.py:122–165` | 防刪正式資產；是用戶明確政策 | 保留報名／邏輯刪除／精確 GC。 | 保留安全／正確性 |
| P10 | roster JSON≤2MiB/≤1000 teams/members≤1000，NT canonical unique、dry-run/明確 apply；`roster_sync.py:62–71,181–208` | 避免一次寫入異常巨大批次及重複身份 | 保留 roster import 資源／身份安全。 | 保留安全／正確性 |
| P11 | 圖形 editor scene undo 40 snapshots，`scene-history.ts:1,44–63` | UI內存預算，非模型生成拒絕 | 保留 editor scene 40 步；影像標註 history 獨立。 | 保留安全／正確性 |
| P12 | 生成/派發一次 claim、每 attempt 獨立 output keys、UNIQUE request/identity、BUSY 不等於已執行、晚回呼不能改新 attempt | 防 CPU/GPU 反覆執行與資料覆蓋，使用者曾遇到重複執行 | 保留任務 fencing／有限重試／callback epoch／資料完整性。 | 保留安全／正確性 |

## 實作與驗收

### 本輪已實作

- 前端：影片常駐播放器，自動上傳、暫停實際 PTS 影格直接標註；單／多／影片獨立 undo/redo/erase；左/右等比圖、masked preview 播放、過期與重傳 fence。64 點仍是現行 Provider wire 容量，超過不丟草稿，清楚提示；不假裝同事服務已改。
- 展示名稱合法標點、UI 不靜默截斷，分頁 1..36 而非限定三值；合法 MIME 依已支援內容辨別；無害回應新增欄位容忍，正式請求仍投影現行契約。要求必填、重名、實際支援類型仍保留。
- Verify：取消預覽尺寸/色彩、ZIP 未引用附件限制、有界結構 GLB/URDF ZIP；原檔 hash 不變，不將成功交付再送 native Render。必要檔、CRC、SHA、外部資源與物理預算仍檢查。Admin 匯出如預覽遺失，原件及依賴仍可完整匯出，報告缺失預覽。
- Render：接受 opaque GLB unknown chunk 和 inert extras、未引用安全 ZIP/7z 附件；允許非零 finite 負尺度鏡像；真實 link/joint 名稱共用現有 255，Compose bufferViews/accessors 共用既有8192，非新增任意容量。原始附件不執行、不遞迴解包。
- DB：0020 只增 10 組配置列（無新 table／column），營運 timeout/flag 動態；前台 BUSY 快照動態；Provider 真正硬截止、Transport、實際推理能力保留實體配置。多行/長錯誤 callback 保留原始 receipt，展示摘要有界，不因此阻斷終態。
- UI：名稱必填標籤同行垂直置中；按鈕/文字有間距；語系為單層下拉；側欄身分與隊伍一致高度；保留既有色彩與版面，草稿改語系可取消留存。

### 實證（公司正式服務與隔離環境必須分開）

| 範圍 | 結果 |
|---|---|
| 前端 | 106 項 unit tests 通過、TypeScript、Prettier、Vite build；Chromium 視覺及角色/尺寸24組、18語系、管理員/唯讀、影片 CFR/VFR、16圖與65點草稿、名稱匯入真實瀏覽器測試通過。Provider 由隔離 fixture 代替，不是公司 SAM3/SAM3D 真實推論。 |
| API | 74 項實際 CPU Render HTTP/交付測試（含 Draco、Meshopt、WebP、Texture Transform、FB_ngon）、136 項裁切 contract；Runtime 73 項 focused 通過、2 項真 PG 測試待 CI；完整本機重跑 587 passed、46 環境依賴 skipped、4 subtests passed；修正舊 RosterDB fixture 後零失敗。 |
| Render | 最終 396 項通過、0 跳過；UR16e、FANUC M-710iD/50M、Kassow KR810 三款實際公開 URDF，附檔前後21/21張 RGBA hash 相同。見 Render repo verification report。 |
| 餘下生產驗收 | Docker/PG/MinIO、公司 SSO 及 Provider 推理與入口上限必須分別驗證。不能將 synthetic provider 或本地 EGL 測試聲稱為正式環境完成。 |

### 不擅自變動的現有契約

- Provider 64 點／64 關鍵影格、正式影片16組、互動 120 秒與 60min TTL：現行明確限制且本地不丟資料；真正取消任意點數需要同事支援、實測後共同切換，避免合法前端與舊後端不相容。
- 7 個輸出視角、全透明／缺件仍交付不完整；獨立補圖／待修復狀態需協議，避免隱藏內容錯誤。
- 輸出容量、場景、native 操作安全限制不調高，實際負載證據不足不可擅改。
- 新增 runtime 值全部沿用已存在的 env 預設與範圍；維運修改 PG 不等於 Provider 真實硬截止或 Gateway 已同步。
