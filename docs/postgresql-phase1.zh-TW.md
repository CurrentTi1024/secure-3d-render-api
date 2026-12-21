# PostgreSQL 第 1 階段：擴充原有資料庫，不切換流量

以 [資料庫與 Worker 設計](postgresql-job-architecture.zh-TW.md) 為準。這次只提供 PostgreSQL schema、Alembic 遷移及可重用的 SQLAlchemy async 資料庫連線管理。不會從舊資料推測隊伍，不進行 backfill，不建立 Worker、不派送 AI job、不更改 API 路由，也不碰 MinIO 檔案。

## 遷移邊界

- `0001_legacy_projects` 驗證 `public.projects(id TEXT PRIMARY KEY, body TEXT NOT NULL)` 才收編；全新資料庫才建立。資料表在其他 schema、是 view、啟用 RLS、欄位或約束不相容時拒絕。不得用 `stamp` 跳過檢查。舊表的資料、鍵值和舊的讀寫路徑保持原樣。
- `0002_workshop_expand` 只新增 8 張正規化表與執行設定，初始值是每 Worker 2、全域 4、每 60 秒 2 筆、查詢 30 秒、回調備援 300 秒、租約 240 秒、心跳 30 秒、對帳告警 45 分鐘、收檔重試 5 次。沒有新 Worker 消費這些設定。上游 ID 命名空間及庫資產 taxonomy 群組驗證等契約仍待後續實作。
- Alembic 使用獨立直連、`NullPool` 和與舊 bootstrap 相同的資料庫 advisory lock。連線關閉釋放鎖。遷移失敗時先檢查原因；回退應用程式版本，不執行破壞性 downgrade。
- 現行 `store.py` 仍保留 psycopg 直連及舊 bootstrap，未切換資料層。新 `AsyncDatabase` 是後續資料庫存取入口，預備 API 每程序最多 5、Worker 每程序最多 2，並有 pool wait、連線、statement、lock、idle-in-transaction timeout。新 manager 不跑 DDL，僅校驗 schema revision。未來同時運行新舊路徑時，連線預算**必須另外計入舊路徑**，不是只有新 pool 的上限；新 runtime 角色不給 DDL，部署時獨立授權所需的讀寫與 revision 讀權限。

## 開發與驗收

在 repo 根目錄安裝 `pip install -e '.[test]'`。用私有設定注入直連 PostgreSQL DSN `WORKSHOP_MIGRATION_DATABASE_URL`（接受 `postgresql://` 或 `postgresql+asyncpg://`，主機與資料庫必填、無 query options）。預設驗證 TLS 服務端主機名；私有 CA 指定 `WORKSHOP_DATABASE_CA_FILE`。只有隔離 loopback 測試可開 `WORKSHOP_MIGRATION_LOCAL_PLAINTEXT=1`。不將 DSN 或密碼寫入 Alembic 設定。

以下指令只用於**空的測試庫**或**存量快照的隔離副本**，不是正式庫的上線指令：

```bash
python -m alembic upgrade head
python -m alembic check
python -m alembic current
python -m pytest -q tests/test_postgresql_expand.py
```

將 `WORKSHOP_PHASE1_TEST_DSN` 指向可寫的、**可丟棄的 loopback 測試 PostgreSQL**，測試會建立並清理臨時資料庫與測試角色。未設定時 PG 測試跳過，不要把跳過當通過。真實回填需先驗證官網提供的可信映射、隔離未映射資料、校對組裝歷史引用並 drain 舊任務。上游 POST／六視角與官網身份契約未確認前，不上線、不切換資料。不以新 schema 推定舊資料已完成遷移。

Alembic 命令從 checkout 根目錄執行；遷移映像日後須明確打包 `alembic.ini`、`migrations/` 和 Python 套件。資料庫需為 PostgreSQL 12 以上才支援遷移使用的 JSONPath（實測 PostgreSQL 17）；部署版本、預期容量及 TLS 由 staging 另外驗證。
