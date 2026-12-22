# 第 2 階段：隔離環境 Worker 行程

**未啟用正式環境。** 這個行程不內建上游網址、GET fallback、預設 AI adapter 或管理員身分；也不呼叫互動 Render。啟用前須完成正式 POST／六視角契約及簽驗聯調。

同 API image、同一 Deployment 內新增獨立 container，覆寫其 command；不用為 Worker 建新的 repository。以下是配置示意，非待套用 manifest：

```yaml
terminationGracePeriodSeconds: 60
containers:
  # 原 API container 及其設定保留。
  - name: generation-worker
    image: <same-api-image-digest>
    command: ["python", "-m", "workshop_api.generation_runtime"]
    env:
      - name: WORKSHOP_WORKER_OWNER
        valueFrom:
          fieldRef: {fieldPath: metadata.uid}
      - name: WORKSHOP_WORKER_DSN
        valueFrom:
          secretKeyRef: {name: workshop-worker, key: pg-dsn}
      - name: WORKSHOP_WORKER_BUCKET
        value: <configured-private-bucket>
      - name: WORKSHOP_WORKER_ADAPTER_FACTORY
        value: <approved-module>:<factory>
    readinessProbe:
      exec:
        command: ["python", "-m", "workshop_api.generation_runtime", "--readiness"]
      periodSeconds: 5
      timeoutSeconds: 3
      failureThreshold: 1
```

此 readiness 是 Pod readiness 的一部分，Worker 不健康時同 Pod API 也會離開 Service endpoints；若日後 API 與生成必須獨立可用，再拆 Deployment。

Factory 是 image 內由部署者指定的 Python callable，接受 `Settings`，回傳非同步 context manager，進入後交付 `Adapters(provider, delivery)`，並負責 adapter（含私有 MinIO client）資源清理。不得接受前端控制 factory、origin 或儲存路徑。PG 連線預設驗證 TLS 與主機名稱；私有 CA 以 `WORKSHOP_WORKER_PG_CA` 傳入掛載檔案。未指定 factory、連不到 PG、Alembic 不相容，或設定列缺失時不得領取工作。

行程執行兩個本地有界短步驟，不是 AI 在途上限。每個新 AI 送單仍由 PG 的 per-worker、global 與滑動時間窗三個門檻共同控制；每次步驟結束立即嘗試拉取，沒有工作才短暫休息。長時間 AI 工作由持久化 slot 管理，不阻塞本地步驟。PG health 每 5 秒探測 schema 與設定列；失敗撤下 readiness，不因暫時連線問題重啟容器或釋放 AI slot。逾期 slot 僅記一次告警（每 pod、每次從無逾期變有逾期），不列 job ID、憑證或 payload；獨立監控事件尚未接上。容器須有可寫的私有 `/tmp`，唯讀 rootfs 請明確掛載 `emptyDir`。

SIGTERM/SIGINT 停止領取新工作，runner 最多等待 20 秒再取消未完成短步驟，之後關閉 adapter 與 DB。Adapter 必須使用實際 I/O timeout 且配合取消，Kubernetes termination grace 是最後防線。不可把本地取消當上游失敗。

**操作限制：不可直接縮短仍被使用的 lease/heartbeat。** 現有 claim 保留領取時的 heartbeat，但續租採用目前的 lease；需先停止所有 Worker、確認沒有活躍租約，再一起調整兩者並恢復。降低 admission/AI slots 不需要中止已在途任務。更短 lease 熱切換的程式化保護仍待加入。
