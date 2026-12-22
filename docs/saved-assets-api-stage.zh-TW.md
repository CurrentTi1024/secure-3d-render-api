# 已儲存模型：隔離環境 API

明確掛載 saved_assets_router 並注入共用的
generation_read_workspace 和 generation_editor_scope。不連正式環境；
舊版「我的模型」未切換，也不自動匯入舊資料。

| JSON POST | 請求內容 | data |
| --- | --- | --- |
| /api/assets/v1/list | 選填 kind（single／assembly）、search、limit（1 到 100，預設 24）、cursor | items、nextCursor |
| /api/assets/v1/status | assetId | 單筆模型摘要 |
| /api/assets/v1/delete | assetId | assetId、deleted: true |

摘要只包含識別值、模型名稱、種類、來源、格式、大小、預覽狀態、尺度及時間。
不輸出 bucket、物件鍵、雜湊、下載網址或檔案內容。未儲存、已刪除或外隊
模型不列出，同樣不可用 status 查詢。管理員可明確指定可讀隊伍，但無法替外隊
執行 delete。寫入限具編輯資格的預設隊伍。

列表逐字搜尋模型名稱，不把使用者提供的 % 或 _ 當萬用字元。
以 updatedAt 加唯一 id 由新至舊分頁，有下一頁才回傳游標。
這是即時列表，不是跨請求快照；資料更新後應重載首頁。

刪除對同隊同資產的重送是冪等，僅設置 deleted_at／updated_at。
仍保留資料列、物件及其原有鍵，不刪組裝，也不把隊伍以外的資產標成已刪除。
本階段不包含模型下載、匯入、組裝儲存、版本覆蓋或替換模型。
