# 私有 Render POST client（候選，尚未接入）

`PostRenderClient` 僅呼叫注入的私有 Render 服務，不跟隨重新導向。呼叫端持有有界逾時且 `trust_env=False` 的 HTTP client，負責連線生命週期；正式網路需由叢集限制 Render 的直接存取。沿用既有 multipart/options 與模型別名，改走 `POST /api/render/v1/{action}`。新版影響範圍是使用者互動；生成 Worker 不呼叫它。

HTTP 413 保留容量語意；HTTP 503 若存在合法整數型 Retry-After 則轉交，不回傳內部錯誤內容。HTTP 200 必須為有效 code/message/data（例如 422 的 URDF 錯誤可顯示）或符合動作的 GLB binary。拒絕 JSON 偽裝 binary、錯誤 media type 和 GLB v2 長度不符。舊呼叫路徑與行為保留，僅共用原本的資料驗證規則。正式切換前須整合 API 路由及匹配 Render 服務，不可單獨量產切換。

驗證：`python -m pytest -q tests/test_render_client_v1.py`。與 Render 隔離版 `39dd24741730327c5331b94238756c9f039602bf` 做真 Uvicorn loopback，VTK 9.7.3／EGL llvmpipe；含模擬傳輸分類和實際 health、GLB、PNG、422 格式驗證，共 14 項通過（0.41 秒）。未驗正式 ingress、憑證、負載或上游服務。

### 回應大小與編碼

新版 client 使用串流接收，先看 HTTP 狀態，非 200 不讀回應內容。
以 Content-Type 和 action 設上限：GLB 32 MiB；frame 5 MiB；
preview-six 8 MiB；inspect 43 MiB（含最大互動模型的 base64 膨脹）；
rig 8 MiB；health 及二進位 action 的 JSON 錯誤 envelope 16 KiB。
有 Content-Length 必須為單一十進位正整數、在上限內，並和實收一致；
沒有長度的串流仍逐段累計，超過立即停止。錯誤與成功皆關閉回應。
只要求並接受 identity encoding（含未宣告 encoding），不呼叫解壓縮器，
防止壓縮後位元數較小卻在解碼後越界。部署代理不可強制壓縮這條私有鏈路；
呼叫端要提供未裝載讀取整個 body 的 HTTPX response hook。
