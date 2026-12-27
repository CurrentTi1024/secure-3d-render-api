# Workshop V2.4 production operations and observability

This is a deployment runbook, not proof of a corporate monitoring integration. No public metrics or workflow endpoint is required. Use the existing central log collector and restricted DB/cluster monitoring role. Do not expose query strings, Authorization, X-API-Key, team names, source filenames, geometry, prompts or model storage keys in telemetry. Log only low-cardinality auth outcome/source; never raw secret values.

## API / Render

- API Docker disables standard access logs and emits sanitized `workshop_api request_id=... route=... http_status=... business_code=... duration_ms=...`. Request ID is server-generated and returned in X-Request-Id; route is fixed registered path or `unmatched`, no user path values. Unknown exceptions return HTTP500 code/message/data without internal diagnostics. Log type + request ID only, not exception messages.
- Ingress must similarly suppress/redact query strings and Authorization. Maintain distinct transport status and business code dashboards; HTTP200/code!=0 is not a transport failure.
- Render already logs fixed action, HTTP status, duration. Observe container CPU throttling, cgroup memory peak, OOM, restarts and 503 rejected frames separately from successful frame latency. Track cold/warm and approximate/exact workload in synthetic performance dashboards, not by logging raw assets.
- Suggested initial alarm: any OOM/restart or geometry confidentiality incident; rising 503 at observed 1 RPS sustained dense baseline; P95 > validated baseline for 5-minute sustained window. These are engineering thresholds, not a production SLA. Recalibrate after corporate load test.
- API identity verification is fail-closed, bounded at 32 active tasks per pod and 5s wait. Repeated 503 from token verifier after recovery (e.g. misbehaving SDK that ignores cancellation) requires operator investigation, not permissive auth fallback.

## Generation queue (restricted read-only monitoring queries)

The job table is user lifecycle and the execution log is the worker lifecycle. A successful AI receipt that releases its permit does not imply its files have been validated/published. Never automatically clear an unknown submission or stale permit simply from a dashboard threshold.

```sql
SELECT j.source_type, j.input_state, latest.state AS latest_attempt_state,
       a.state AS asset_state, count(*) AS jobs,
       EXTRACT(epoch FROM clock_timestamp()-min(j.created_at)) AS oldest_age_s
FROM workbench.generation_jobs j
LEFT JOIN LATERAL (
  SELECT id, state FROM workbench.job_execute_log e
  WHERE (e.job_id,e.workspace_id)=(j.id,j.workspace_id)
  ORDER BY e.attempt_no DESC LIMIT 1
) latest ON true
LEFT JOIN workbench.assets a ON (a.attempt_id,a.workspace_id)=(latest.id,j.workspace_id)
GROUP BY j.source_type,j.input_state,latest.state,a.state;

SELECT j.source_type, e.state, count(*) AS attempts,
       count(*) FILTER (WHERE e.admitted_at IS NOT NULL AND e.released_at IS NULL) AS active_ai_permits,
       count(*) FILTER (WHERE e.lease_until < clock_timestamp() AND e.finished_at IS NULL) AS expired_leases,
       count(*) FILTER (WHERE e.observed_state IN ('unknown','transport_error') AND e.released_at IS NULL) AS unreconciled
FROM workbench.job_execute_log e
JOIN workbench.generation_jobs j ON (j.id,j.workspace_id)=(e.job_id,e.workspace_id)
WHERE e.finished_at IS NULL
GROUP BY j.source_type,e.state;

SELECT j.source_type, count(*) AS finished_attempts,
       count(*) FILTER (WHERE e.state='failed') AS failed_attempts,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY EXTRACT(epoch FROM e.finished_at-e.admitted_at))
         FILTER (WHERE e.admitted_at IS NOT NULL) AS p95_attempt_s
FROM workbench.job_execute_log e
JOIN workbench.generation_jobs j ON (j.id,j.workspace_id)=(e.job_id,e.workspace_id)
WHERE e.finished_at >= clock_timestamp()-interval '1 hour'
GROUP BY j.source_type;
```

Use a dedicated monitoring database role with bounded query timeout; never let monitors alter queue state or application data. Monitor global/source permit configured values alongside live usage; PG transaction/connection-pool timeout and saturation, unknown submission age against runtime policy, input expiration/candidate cleanup errors, asset verification lag, worker restarts. Compare provider known duration (2–6 minutes is user planning assumption) with actual receipt timing; provider outage does not authorize permit release. The current 4 Pods × (API+two Worker pools) must fit corporate PG connection budget plus rollout surge. Alert on sustained queue age above agreed capacity, not on one ordinary six-minute task.

Local TLS/HTTP synthetic integration and four-Pod render benchmark are documented separately. Actual central dashboards, enterprise alert routing, production ingress access-log policy, company PG roles and retention are release gates. No extra queue technology or observability service is required in the seven-AP architecture.

## Callback mode and Prompt Check

The shared PG permit remains held for unknown granted compute. Aggregate replica
snapshots using MAX (shared ledger), not SUM. Track source-scoped claim, BUSY, terminal
callback and reconciliation outcomes; no request payloads, storage keys or IDs as
metric labels. For safe recovery see the current Image2CAD and Text2CAD runbooks.
Text Prompt Check has its own four-inflight limit, 300-second total deadline, and
no generation permit or PG connection while waiting. Instrument saturation,
timeouts, question/confirm/passed, stale or invalid conversation receipts, and bounded expiry/GC independently of generation queue metrics. Never log full conversations or provider feedback.

A historical synthetic database benchmark (2026-12-23, PG16, 1CPU/512MiB,
100,010 attempts, 10 active) measured a filtered active/window row query at
0.074ms vs 55.882ms full aggregation. Those timings do **not** represent the
current durable dispatch-window algorithm, or production RPS. Verify current
query plans, row widths, locks and pool limits with the real deployment corpus.
