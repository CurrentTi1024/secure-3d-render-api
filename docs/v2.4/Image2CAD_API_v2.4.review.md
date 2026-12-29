# Image2CAD V2.4 联合设计评审记录

原则：最小必要设计，生产级可靠性；每轮由架构与资深后端独立核对后联合汇总，按实际 findings 修订。评审通过不等于代码、真实模型服务或生产环境已通过。实现前至少五轮。

| 轮次 | 输入提交 | 架构/后端联合发现与修订 | 修订提交 |
|---|---|---|---|
| 1 | 22792eb7481d546aabde8f3fe7880e068a13583a | grant 同实例重放与原截止时间；BUSY CAS 完整重置、真实 GPU 释放、持久全局速率窗口、receipt 留存和切换保护 | 08e89c3836e82be53e22829376a7d74057d2bc8d |
| 2 | 08e89c3836e82be53e22829376a7d74057d2bc8d | 排空切换顺序；停止证据与交付验证分离；回调重送与永久错误处理；单次 running；JobSummary/Detail 实际视图；ACK schema；真实 render 总响应限额；source 身份与人工对账证据 | 9ff4d824ba5348d74a9df75a6616757bdf43fe4b、5bba6486e2fbfe9a40d102b413d225d9e4e2109c |
| 3 | 9ff4d824ba5348d74a9df75a6616757bdf43fe4b | 混合协议统一全局速率计费、锁顺序、持久 admission gate 与上传恢复、lease 无关的未授权撤销、已有 attempt 状态映射、配置修订与计数分离、失败交付 GC、窗口持久屏障及 migration 降级约束；9 表可保留 | 7dd788d41904febce4b5216e055b3f3aad735523、c81ee5a298aec8967955314036038176074de569 |

| 4 | c81ee5a298aec8967955314036038176074de569 | 旧版滚动窗口切换屏障、真实私网 workload 身份与代理隔离、MinIO IAM 边界、审计人工对账、优雅下线、资源与回调监控 | aced3fd2f889f63084a191dcaf4dc3294584e260 |
| 5 | aced3fd2f889f63084a191dcaf4dc3294584e260 | 两位审查者均认定可进入实现；严格 wire schema 与语义验收分离、降限自然排空不得误告警；架构/九表/14接口/兼容性无剩余阻断 | 62bb32764a505c8db0666528a6504c1fd87a3afb |

**设计 GO，生产发布 NO-GO（待代码及真实联调验收）**。正式服务需具备单 Pod 真实计算名额、独立分割能力、多 Pod session 共享 MinIO、真实内部身份授权、MinIO 条件写和 TLS IAM、官网权限、混合协议迁移、故障注入和 CPU/GPU/内存/延迟测试。七视角以不对称已知几何标定。尚未取得这些生产证据，不能宣称已无风险。

## 2026-12-28 視頻無狀態契約重新審查（歷史方案，已被下方 12/29 08:21 定案取代）

| 審查面向 | 改善點 |
|---|---|
| 狀態歸屬 | 移除 provider current revision、objectId、lease 與 fence；完整 prompts 由前端按本地編輯序列保留，任意 Pod 重建推理。 |
| 一致性 | 來源／結果不可變；條件 create 指定唯一發布結果，重試同 requestId 同快照返回同一 propagationId；不同快照409。無持久 GPU session。 |
| 身分 | videoId 不再當認證；模型端驗證代理簽署身分，原片與結果綁定 owner，close 不能刪除他人資料。 |
| 業務邊界 | job/create 選定資料含 propagationId 及完整16 mask，API 驗證實際原片與 PTS；B execute/D callback 外層不變，不增加 PG 表。 |
| 交付風險 | 固定期限、close marker、有界候選與分段 mask、儲存故障 503；切換前排空舊視頻任務。尚無真實模型 repo／K8s 生產驗收證據。 |

發布門檻：按 §1.7.3 完成真實 provider 多 Pod、MinIO 原子 create、認證及故障注入。合成 fixture 或 schema 驗證不等於真實模型實作與性能已通過。


## 2026-12-28 互動 Mask BUSY 補充審查

- 四個互動端點使用唯一 HTTP200 429 / Image2CAD busy. / null 未受理結果；模型未開始推理／寫入，與正式 generation execute BUSY 完全分離。
- 前端初始 + 最多三次退避，保留原 requestId 及 payload，取消或切換來源停止；僅精確 BUSY 抑制中間 warning，其他失敗立即提示，不誤重送。
- 真實公司模型服務的容量門檻、快拒絕、多 Pod 與 GPU/CPU 共享壓力驗收仍待 provider；不把合成 fixture 誤列為正式上游實測。


## 2026-12-29 無狀態影片精簡（歷史審查；最終正式輸入以 08:21 新章為準）

| 輪次 | 發現 | 定案與驗收 |
|---|---|---|
| 1 模型語義 | SAM3 Video Predictor 本身有 start/add-prompt/propagate/close 推理 session，不能假定跨 Pod 可序列化；重複上傳 200 MB 或用瀏覽器截圖替代真實來源幀均劣化效能／一致性。 | 保留 upload/segment/propagate；每次推理重建 request-local SAM3 狀態、按 canonical 快照重播並在 finally 釋放，保留原片真實 PTS／尺寸。SAM3D Objects 官方單影像＋Mask，16 幀整合是本團隊業務而非模型官方保證。 |
| 2 資料生命週期與並發 | 舊 close marker 造成 close-vs-publish 競態、瀏覽器離頁不可靠；owner+ID 不是授權替代；跨 Pod、ACK 遺失及條件 create 必須核對。 | 刪除公開 close；固定 60min logical TTL，拒絕近到期新計算，發布前重核驗；安全期後 lifecycle；原片＋快照、不可變結果及 request receipt 共用 MinIO；逐請求校驗簽署身份與 owner，無新的 PG／Redis／sticky。 |
| 3 UX 與規模 | 最多 18,000 幀即使每批30仍≥600次請求，Base64 PNG 及瀏覽器逐幀同步負擔過大；canGenerate=false 丟失結果不能讓 user 查核。 | 刪除 masks，改一支 POST video/preview 回原生 MP4（≤32MiB、≤180s、H.264/yuv420p、時間軸一致）；傳播成功（含 insufficient）都必須有 MP4；真正推理／編碼失敗非零且不得發布。前端取消舊快照、播放核對後才能生成，16 原尺寸 mask wire 不變。 |

實作後驗證：跨獨立 FastAPI app 共用 object-storage double、相同 requestId 的條件發布競爭、orphan 不可讀、owner／偽造身份、TTL、BUSY、FFmpeg 影片真正編解碼、insufficient 可播放／不可生成、存儲缺失、編碼失敗，見 validation.txt。合成 provider 不含 SAM3，不代表實際模型 GPU、K8s/MinIO、網關容量或真實 VFR/方向品質驗收已完成；這些仍為發布門檻。

參考：[SAM3 官方實作](https://github.com/facebookresearch/sam3/blob/main/sam3/model/sam3_base_predictor.py)、[SAM3D Objects](https://github.com/facebookresearch/sam-3d-objects)。


## 2026-12-29 #11 多圖片設計（歷史審查；8 張上限及舊影片格式已被 08:21 定案取代）

| 輪次 | 發現及改善 |
|---|---|
| 1 業務／模型 | 每張不同視角圖片獨立分割核對，屬同一物體非批量多模型；SAM3D Objects 官方單影像並不保證融合。復用 image/segment，僅全部有效且 user 確認後同一次 job/create；不新增 API／sourceType／Job。真正多視角融合須模型團隊實作並驗證，預設關閉，不能把合成 fixture 證明當成真實模型能力。 |
| 2 一致性／安全 | 重複 file parts 順序與每張 SHA/尺寸/mask 一一綁定；頂層 scalar SHA 只保留原單圖／影片；禁止 client ZIP，服務端安全固定文件名/ZIP_STORED。使用既有 upload owner/fence/atomic queue，SHA 綁定實際 ZIP 和每張原件；同 id 異內容/順序拒絕，不能寫半件、不能讀任意路徑。模型端重新核對 bundle、不得選第一張偷偷成功。 |
| 3 資源／部署 | 2–8 張、DB `image_max_mb=10`／`video_max_mb=200`／`video_max_seconds=180`／`multi_image_max_count=8`，十進位 MB；硬上限 photo20MB、video200MB、aggregate100MiB、解碼像素總預算；多張必須順序處理、各圖片分割仍用 BUSY 三次退避，避免大量並行、Multipart 及 ZIP 暫存有界。`access/context` 明示能力。配合同版本 provider，預設關閉；回退時阻止新接入/派送並按舊機制排空已授權執行，避免舊服務把 ZIP 當單圖；追加 0016 共用配置 migration（只 seed 四個 business 配置、不新增表）。 |

實作驗證：新版 schema 的單／多混合、過少/過多、非法欄位、傳錯型別、重複 view 等拒絕；合成 Provider 真實 JPEG+PNG 壓縮包、各圖 SHA／尺寸／binary mask、錯順序、缺檔、重複 SHA、壓縮變體、錯名、錯 SHA 或 mask、同 execution replay 及既有 callback 路徑；不證明真實模型融合。正式 provider、K8s 與真實多張圖片物件重建屬發布阻擋門檻。

## 2026-12-29 08:21 正式影片 16 組來源與資產保留（最新，取代上方舊版影片與 8 張定案）

| 審查輪次 | 問題與改善 | 結論及不可省略的驗收 |
|---|---|---|
| 1 · API / wire / 容量 | 正式生成仍傳原 MP4，讓前端二次傳檔、Workbench 再解碼，卻不具模型必要性；把所有幀塞 JSON 又失去資源界線。 | 原片只在 Provider 完成前置 SAM3；成功 propagate 回恰16組原尺寸實際解碼 RGB frame（PNG/JPEG，單張2MiB、合計32MiB）＋mask（同上），JSON≤96MiB。逐幀 hash/尺寸/格式、二值非空 mask、幀序及 PTS 嚴格升序；靜止畫面可重複位元組。正式 job/create 為16個 ordered files，server 自建 ZIP＋selection（fileName），無新 Provider 路由、無原影片、無額外輸入欄位／表。Workbench 不假稱重驗原片全時間軸／來源證明；實際 SAM3D 16 幀融合待上游驗證。 |
| 2 · 生命週期 / 故障與清理 | 無狀態不等於永久暫存，切換、過期和在途回應可能覆寫新草稿；完成資產若依賴 Provider TTL 或 Job 中間檔會被 GC 中斷。 | 同一 Provider 60min expiry，不追加 close/renew；任何 Pod 不共享推理狀態；前端過期提示、不任意中止在途請求，未完整重準備、完整 pairs＋可播放 preview 即獨立不再有 TTL。切換確認與取消舊回應；未提交無 Workbench PG/MinIO，已提交關頁不取消。驗證成功與來源保存同交易後，候選 pending_review 保留供續用、不隨時間廢棄；日級 GC 才能清理過期中間輸入，失敗可重試期間保護。明確 discarded 依既有90日及安全期。 |
| 3 · 資產粒度 / 安全／跨版本 | 舊資產只留圖，不足復現正式分割，卻不該囤原片、全時序 masks 或問答；PG/MinIO 不可假稱同一 transaction。 | 既有 assets.source_material tagged JSONB：image/video 精確有序來源圖片與最終 mask（巢狀 descriptor），text 最終 prompt。圖與 mask 私有、同序同候選位置，hash/型別/大小/etag 核對；所有新來源成對，歷史僅圖可讀不補造。保留源於 file_ops 既有 fence + pointer atomic publish，故障不發布部分資料；GC 精確 source keys 引用保護含邏輯刪除；無新表、無前端原模型或 MinIO key。切換時排空舊 MP4 任務，拒絕舊 queued/retry，保留歷史可讀。 |

以上是設計審查，並非將歷史綠燈冒稱新驗收。新實作的真實 PG/MinIO/Browser、跨 Pod 及合成 provider 的現行測試數據以最新 CI 及驗收記錄為準；公司實際 SAM3/SAM3D Objects、原始影片 PTS/方向、多視角重建品質、資源與代理尺寸上限尚未實際聯調，均須通過才正式切換。
