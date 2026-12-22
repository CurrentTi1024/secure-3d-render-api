# PostgreSQL 回應逾時與測試隔離

## 判定

完整測試曾在「終止閒置連線後重連」停住；只有 event-loop selector stack
不足以判定正式 pool 失效。相同原版 b31c80b 測試，在使用 pg_ctl 並將
伺服器 stderr 寫到檔案的隔離 PG19.0 上，連跑八次，全部通過。

原本完整測試執行器以 embedded-postgres 的 Node 子程序讀取 PG stderr，
又在 Node 同一執行緒用 spawnSync 等 pytest，使得日誌 pipe 無法持續
排空。以同一 PG 和同一個合成日誌負載重現：spawnSync 2.5 秒逾時，
改成非同步 spawn 並等待退出，164 毫秒正常結束。測試執行器不得同步
阻塞日誌讀取者；可用非同步 spawn，或 pg_ctl 將日誌直接寫入檔案。
此證據說明測試環境的確可造成停滯，並非正式 pool 故障的證據。

## 獨立防線

保留服務端既有 statement_timeout、lock_timeout 和 idle transaction 限制。
asyncpg RPC 逾時設為 statement_timeout 加兩秒，正常先看到 PG 的明確錯誤，
當連線仍存在但伺服器已不回訊息時也不無限等待。預設 15s 服務端／17s 驅動端。
AsyncDatabase.transaction 另設總時間（預設 44s，包含 pool、連線及 SQL）；
dispose 也有截止時間。操作因逾時中止不等於 COMMIT 一定未送達，不應無條件重送。

使用可控制的本機 TCP 測試中繼，在握手與第一次真實查詢成功後，故意不轉送
後續 PG 回應；asyncpg 依設定期限結束，無需等待外側 watchdog。測試斷線
也在別的 thread 使用獨立超級使用者、有限等待的 pg_terminate_backend，
並在 24s watchdog 超時回報具體執行階段。隔離 migration/runtime suite 12 項
通過，加上修改後重連測試六次獨立重跑均成功。
