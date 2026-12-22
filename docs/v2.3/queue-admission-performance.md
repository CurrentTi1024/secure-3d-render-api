# V2.3 派工統計熱路徑：歷史任務累積驗證

2026-12-23，本機 PostgreSQL 16 隔離容器，1 CPU / 512 MiB。使用 **100,010 筆合成 execution records**（不含企業資料，非 production 負載），其中 99,990 已過期完成、10 近期已釋放且仍在窗口內、10 舊但尚未釋放。共 100,010 筆 job；相同的 job ID join、兩個 partial indexes 與 count filter。global 窗口 60s，source 窗口 120s。

| 項目 | 原始全表聚合（固定 statement timestamp 以公平比較） | 加入必要列 predicate |
|---|---:|---:|
| active / worker / recent global / scoped active / scoped recent | 10 / 2 / 10 / 7 / 7 | 10 / 2 / 10 / 7 / 7 |
| EXPLAIN ANALYZE execution (單次 warm) | 55.882 ms | 0.074 ms |
| shared buffer hits | 1,375 | 64 |
| join input execution rows | 100,010 | 20 |
| plan | Seq Scan + Hash Join | BitmapOr (active_admission, start_window) + Nested Loop |

這是單次查詢微基準，約 755 倍的 execution time 差距，不是端到端 RPS 提升 755 倍，也未模擬多 Pod/正式表的 row width、I/O 或實際網路延遲。

## 實作

- 將 admission counts 限定於仍消耗 AI permit 的紀錄，或 global / source 較長的啟動窗口內的紀錄。已釋放但尚在窗口內仍須計入 starts；超過兩個時間窗口的未釋放任務仍須計入 active。
- 以同一 SQL statement 的 `statement_timestamp()` 為所有窗口的統一時點，避免查詢途中時點漂移；在已鎖定的 global/source config row 之下使用。新 admission 時間仍由資料庫 `clock_timestamp()` 寫入。既有鎖順序、lease、fence 和 worker 許可釋放邏輯不變。若在查詢後窗口才過期，這輪僅保守拒絕 admission，下一輪再判斷。
- 沿用既有 `start_window`、`active_admission` partial indexes，**不修改 PG schema、ERD 或歷史 Alembic migration**。
- 本機合成表重現：以 `generation_jobs(id bigint primary key, source_type text)` 和 `job_execute_log(id bigint primary key, job_id bigint, admission_worker bigint, admitted_at timestamptz, released_at timestamptz)` 建立上述兩個原有 partial indexes，填入前述三組記錄，ANALYZE。比較同一 query 的 `EXPLAIN (ANALYZE, BUFFERS)`，只增減這個 predicate：

```sql
WHERE admitted_at IS NOT NULL AND (
    released_at IS NULL
    OR admitted_at > statement_timestamp() -
                     make_interval(secs => :longer_window_seconds)
)
```

正式環境驗收仍需實際已結束任務累積、8 workers、production query plan 與 data retention 的監控，不能假設 optimizer 一定採相同計畫。

Local full release regression after the change: 54 passed, 0 skipped, 94.05s, one pre-existing Starlette/httpx warning. Real disposable PG 16 / MinIO / new CPU Render container; all three survived with OOM=false and were removed. The new distinct-window test verifies a released start outside global 30s but inside text 120s is counted; an unreleased permit older than both windows still blocks admission; confirmed failure releases it. Existing 75-team/8-worker concurrency and fenced recovery tests passed.