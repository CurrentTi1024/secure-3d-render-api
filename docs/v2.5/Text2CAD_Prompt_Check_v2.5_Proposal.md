# Text2CAD V2.5｜描述品質檢查（Prompt Check）接口提案

**狀態：待接口聯審、上游確認；不改動已驗收的 V2.4 契約。** Text2CAD 新任務固定生成 URDF + 相依 Mesh 的 ZIP（7 張視角 PNG）；使用者不選 GLB／URDF。既有 GLB 資產與已受理的歷史工作保留相容。

## 1. 使用者流程與動畫

維持原 Text to CAD 頁面布局：模型名稱（不可編輯 SINGLE- 前綴）、描述、提交生成。移除模型格式選擇。不新增頁面、對話框或第二個檢查按鈕。

| 狀態 | 界面 | 行為 |
|---|---|---|
| 編輯 | 描述＋「提交生成」 | 允許中英文等自然語言；不強制填尺寸，僅在關鍵工程條件缺失時提出修改建議。 |
| 檢查中 | 品質檢查區內的小機器人追逐發光 CAD 方塊；「正在檢查描述品質（通常 10–60 秒）」 | 送出後鎖定這次輸入和按鈕，阻止連點；15 秒後補充「正在確認模型需求，請稍候」。非百分比、非假進度。 |
| 通過 | 機器人追到方塊、勾號；「描述符合要求，已加入佇列」 | 只有收到有效 Job receipt 才導航任務中心；不再要求按第二次。 |
| 需修改 | 機器人停下，描述框下方顯示 1–5 條可操作建議 | 保留用戶原文、模型名稱，修改描述後再提交；不建立任務、不占生成配額。 |
| 檢查服務異常 | 「暫時無法完成檢查」＋重試 | 沿用既有 HTTP error／業務 warning；同一未變輸入用同 requestId 重試。不因錯誤直接生成。 |

動畫不妨礙正常資訊閱讀；手機與桌面一致，靜態文案 18 語系，動效支援減少動態效果設定、ARIA 狀態提示。提供本頁中快速示意，不將模擬秒數呈現為真實服務效能。

```mermaid
sequenceDiagram
    participant U as 使用者
    participant F as Frontend
    participant A as Backend API
    participant P as PostgreSQL
    participant C as Text2CAD Service
    participant W as Text2CAD Worker
    U->>F: 填寫描述、提交生成
    F->>A: text-create(requestId, name, prompt, locale)
    A->>P: 短交易：隊伍權限、既有受理收據
    alt 已受理且指紋一致
        P-->>A: 原 Job 收據
        A-->>F: 原 Job 收據，不重複檢查
    else 首次提交
        A->>C: prompt-check（非同步 HTTP 等待）
        Note over F,C: 小機器人追逐 CAD 方塊，無假百分比
        C-->>A: passed / feedback
        alt 品質不足
            A-->>F: code=0, passed=false, feedback
            F-->>U: 內嵌修改建議；未建立 Job
        else 通過
            A->>P: 重新驗證權限與限制，原子建立 URDF Job
            P-->>A: Job 收據
            A-->>F: code=0, Job 收據
            W->>P: 依全域/來源配額領取
            W->>C: generation/execute（固定 URDF）
        else 檢查錯誤或逾時
            A-->>F: 503/504（或既有已受理收據）
        end
    end
```

## 2. Text2CAD 生成服務端：Prompt Check

**POST /api/v1/generation/prompt-check**（依已定 V2.4 generation/execute 路徑風格。私網呼叫，不對瀏覽器開放。）檢查服務只分析自然語言的可生成性，不建立 CAD 生成任務、不耗用生成 Worker 配額。上游可用獨立 I/O 併發與 API Key 管理。

### Request

```json
{
  "requestId": "45ba51f1-64f8-4c7d-a7db-ff5a271b2061",
  "prompt": "設計一支兩指夾爪，可夾取 50 mm 方形零件，夾爪開合行程約 40 mm，安裝面固定。",
  "locale": "zh-TW"
}
```

- requestId：沿用平台提交的 UUIDv4 作為追蹤識別；不是權限憑證，也不可只靠 requestId 在上游跨隊快取判定。
- prompt：去掉首尾空白後的精確 Unicode，沿用 V2.4 1–32000 字元規則；不得在檢查和生成間偷偷改寫。
- locale：選填，18 語系之一；只影響建議語言，非品質判定變數。
- 不新增 format：生成方案為 URDF；原 execute 的 options.format 若上游仍依賴，平台固定傳 urdf。

### Response：符合品質（HTTP 200）

```json
{"code":0,"message":"Success","data":{"passed":true,"feedback":[]}}
```

### Response：需修改（HTTP 200）

```json
{"code":0,"message":"Success","data":{"passed":false,"feedback":["請補充夾爪需要夾持的物件尺寸。","請說明夾爪是平行開合或旋轉式。"]}}
```

passed=false 是檢查有效但內容需修正，不是 HTTP 或業務例外。feedback 1–5 條，每條 1–512 字元純文字（前端以文字顯示，不解析 HTML），不要求評分、重寫整段 Prompt 或過度標準化。URDF 需能合理表達連桿與關節；對不可確定的關鍵規格提出精簡建議，不自行猜測尺寸；簡單治具可用固定關節，不強迫每件模型都有可動關節。服務內部的 LLM、Key 配額、判定邏輯由上游負責。

服務不可用、逾時、JSON 不符合 schema、無法確定結果：HTTP 503／504 或既有明確非零 code＋英文 message；不能假回傳 passed=true，不能產生 Job。

## 3. Workshop Backend API：沿用 text-create，新增品質分支

**POST /api/v1/job/text-create**。不新增公開 prompt-check endpoint、不需要 token、不新增 PG 表。Browser 僅呼叫一次；後端在建立新 Job 前必須獲得真實的 passed=true。

### Request（新任務）

```json
{
  "requestId": "45ba51f1-64f8-4c7d-a7db-ff5a271b2061",
  "name": "兩指夾爪",
  "prompt": "設計一支兩指夾爪，可夾取 50 mm 方形零件，夾爪開合行程約 40 mm，安裝面固定。",
  "locale": "zh-TW"
}
```

沿用 requestId、模型名稱及描述校驗；名稱不帶 SINGLE-，固定由平台產生。新 schema 不接受使用者的 options.format；平台內部固定 URDF（儲存為 ZIP），與上游契約確定後才切換。

### Response：通過並建立任務（沿用 V2.4 JobResult）

```json
{"code":0,"message":"Success","data":{"jobId":"J001","attemptNo":1,"phase":"queued"}}
```

既有合法重放可回傳原本 Job 收據；不新增 passed:true 或多餘狀態欄位，避免改壞現有成功契約。

### Response：品質不足（新增成功分支）

```json
{"code":0,"message":"Success","data":{"passed":false,"feedback":["請補充夾持物件的尺寸與開合方式。"]}}
```

此分支沒有 jobId、phase 或 attemptNo，沒有在 PG 建立生成任務；必須保留表單。UI 按明確聯合型別處理，只在收到合法 Job 收據後轉跳。

### 異常（沿用 V2.4）
- HTTP error → Axios error message；HTTP 200 + code≠0 → warning（後端英文 message）。
- 檢查超時／沒有回應 → HTTP 504/503；不可自動執行生成。
- requestId 相同但 canonical name/prompt/固定 URDF 指紋不一致 → 409；內容修改後用新 requestId。
- 重新送出同一未變內容時，先核對已持久化 Job 收據；即使檢查服務不可用，已受理的精確重放仍可回應原收據，避免重複建立 Job。
- 若品質失敗或逾時而同時有另一重放成功提交，最後再次查核收據，已受理收據優先。多 Pod 可能重複執行純檢查但絕不可重複建立生成任務；不為純檢查新增一張排隊表。

## 4. 生產保護與切換

1. 驗證身份／既有工作區和輸入後短交易查 requestId，放回 PG 連線，再異步呼叫上游品質服務。不可將資料庫交易／連線、生成併發許可拿著等待 10–60 秒。
2. 建議候選初始值：檢查總時限 75 秒（包含連線和回應讀取）；API/Gateway route timeout 至少 90 秒；前端單獨 text-create timeout 100 秒；不調大全站 Axios timeout。以真正上游耗時、閘道限制再確認。回應有大小上限（64 KiB），UTF-8/JSON 嚴格校驗，拒絕重導向、異常內容。檢查 I/O 獨立 bounded pool／每 API Pod 初始 4 in-flight、候位有界、429／503；正式 gateway per-user rate limit 與上游 API Key 配額協調配置（不是已測 SLA）。
3. 通過後重新確認相同身份／隊伍及有效權限、上游 protocol/admission gate，短交易以既存 request fingerprint、唯一性與交易鎖建立固定 URDF Job。將最少量的檢查記錄（如 checkedAt、precheck policy revision、prompt 摘要）放在現行 job 私有資料或同 JSON 的服務端欄位，worker 僅轉送既定 prompt/options；不得信任 browser passed 欄位。無第十張 PG 表。
4. 既有已通過的 URDF Job 失敗重試保留同 job/immutable prompt，不需再次檢查；政策需重驗時明確拒絕重試並回到可修改的描述流程。舊 GLB 已受理 Job 須先排空或維持舊 provider 相容，不轉換成 URDF；若上游已終止 GLB 支援，清楚提示以新 URDF 任務重新提交，避免默默改類型。
5. 使用者離開或中斷連線：不保證取消已進行的提交；同 requestId 重試能安全查收據。建議重用既有 Router blocker，在品質檢查／受理未確認時保護表單，必要離開前提示可能已提交；重返可查任務中心，不呈現假任務。提交完成後解除阻擋。
6. 正式模式開啟前，須先上游實際驗收、對應前端與後端版本同步、Ingress timeout 及 rate limit 實測。開啟品質閘門後服務不可用應 fail closed；不得為了可用性直接略過 Prompt Check。Image/Video to CAD 與 Render 不受影響。

## 5. 驗收情境

| 類別 | 測試 |
|---|---|
| 品質 | 有效／不足／空 prompt／Unicode 邊界／控制字元；固定 URDF；忽略或拒絕惡意 client passed/options。 |
| API 契約 | 明確成功／品質不足／失敗 envelope，passed=false feedback 不可空、passed=true feedback 空；錯型／extra／HTML 顯示／過大 JSON。 |
| 10–60 秒 | 實際延遲 10/30/60/75+ 秒，無 PG connection 持有、無生成 slot；timeout、斷線、gateway/前端 timeout、限流與上游 error。 |
| 冪等 | 並發相同 requestId、回應遺失、重試、不同內容同 ID、通過後權限撤銷、跨隊與不同 actor；最多一個 Job。 |
| 兼容 | 舊 GLB/URDF 已受理工作與資產可讀、不破壞失敗 Job 原有重試語意；新 URDF ZIP 七視角。 |
| UI | 無格式按鈕；跑步動畫與真實終態決策，雙擊、逾時、返回、手機、減少動態效果、18 語系、Demo 使用同語意但不調正式 checker。 |

本提案的 OpenAPI JSON、示意 HTML 與 V2.4 基線分開維護；正式實作前依上游實際接口聯審。


**提案驗證（非正式服務）：** OpenAPI 2 個 POST、7 個合法例子與 8 個反向 schema 測試通過；Chrome 實際播放動畫、品質不足／通過／服務異常流程，桌面及手機布局已目視確認。正式 API 尚未實作或聯調。
