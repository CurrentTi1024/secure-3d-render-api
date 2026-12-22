# 舊資料切換前的離線盤點

工具只接受合成或已核准的隔離測試資料，不連 PostgreSQL 或 MinIO，
不讀取連線設定，不修改輸入檔。只輸出統計，不輸出識別值或檔案路徑。

    PYTHONPATH=src python -m workshop_api.legacy_inventory --fixture ./synthetic.json

輸入是明確限定的 UTF-8 JSON fixture（不是 SQL dump），例如：

    {"projects":[{"id":"synthetic-workspace","body":{"assets":[],"nodes":[],"undo":[],"redo":[]}}]}

id 和 body 對應舊資料列；body 為解析後的物件，不是 JSON 字串。
上限 32 MiB。格式或讀取錯誤以退出碼 2 回報，不包含輸入內容。
退出碼 0 只表示盤點成功；工具永遠不核准切換。

- 核對組裝與發佈快照釘選的模型版本、舊場景節點、撤銷／重做引用。
- 分列孤兒、版本次序不一致、歷史幾何異動、無法驗證歷史摘要、軟刪除及已知進行中工作。
- 即使 GLB 摘要相同，仍另外比較 URDF 來源摘要、參數及尺寸。
- 正式事件與隊伍識別值必須從官方來源確認，不能從舊專案鍵猜測。
  還需另驗證物件存在及完整性，並決定如何保留釘選幾何和處理未完工作。
  歷史資料有缺漏時，不得自動把引用改成當前模型。
