# Generation admission configuration (staged)

Unpublished, global administrator only. The official verified identity adapter is required.
POST `/api/job-runtime/v1/read` with `{}` retrieves the current settings. POST
`/api/job-runtime/v1/update` changes any supplied subset of four integer values:

- `worker_concurrency`: AI reservations per worker; 1–100.
- `worker_global_concurrency`: total AI reservations; 1–1000.
- `admission_limit`: new reservations per rolling window; 0–1000. Zero pauses new
  submissions while the service continues processing and collecting admitted jobs.
- `admission_window_seconds`: rolling window length; 1–3600.

Updates serialize against admission via the same PostgreSQL singleton row. Lowering
a limit blocks new admissions when over the cap; it never evicts active work.
Lease and heartbeat are read-only here: older claims can keep a previously
sampled heartbeat cadence. Changing either requires a coordinated rollout with
workers drained. Poll/collection settings are also outside this endpoint's scope.
This is an AI provider control, not a render-service setting.
