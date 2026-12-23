# Private Render integrity retry verification (2026-12-23)

## Exact release evidence

- API runtime `723d0d48ae04e1ae9345ffe1be2a457a6e2be132`, tested API candidate `0d1e19292eb07bec567037851664816622f18c6a` (test-only changes after runtime commit).
- Render tested candidate `61b3c8138c406ccc43d2a22f4d183ca74886f071`; private marker runtime `2baf28dbefb7f7464a699f48588df8a81b1b8e39`.
- Actual disposable loopback PostgreSQL, MinIO and Linux CPU Render with 1 CPU / 2 GiB memory, required per-asset integrity enabled. Official identity/provider integrations remained synthetic test doubles. No production data, production deployment, or product capacity benchmark.
- Full V2.3 release suite: **102 passed, 0 skipped, 89.72 s**. Release runner `WORKSHOP_V23_REQUIRE_RENDER_INTEGRITY_TEST=1` and `WORKSHOP_V23_REQUIRE_RENDER_RETRY_TEST=1`. Sanitized release-log SHA256: `21390dc8ec63b4c8b56c670c45b0500030d1acd54580bb74f27806e73a977f1f`.
- Render peak: 639,668,224 B (~610 MiB); aggregate Render CPU usage 23.737153 core-s during the suite; no OOM/restart, all three disposable services removed.

## Measured fault cases

A test-only HTTPX transport changed one byte of a small, explicitly known synthetic GLB after constructing multipart headers, without changing byte count or integrity assertions. The request traversed the actual private HTTP service. The caller never rewrites persisted source bytes.

| Case | Private HTTP sequence | Attempts | Public outcome | Measured elapsed |
|---|---|---:|---|---:|
| First transfer damaged, second unchanged | 503 marker, 200 | 2 | PNG frame | 1.032 s |
| Both transfers damaged | 503 marker, 503 marker | 2 | Generic 503 | 1.015 s |
| Synthetic generic busy response (test transport, not measured overload) | 503 no marker | 1 | Generic 503 | 0.016 s |
| 1 s configured read/write timeout budget, damaged transfer | 503 marker | 1 | Generic 503 | 0.031 s |

First-to-second request delay was 1.0 s in the two retry cases. Retry read timeout was reduced from 45 to 44 s. These are observed local small-fixture results, not an absolute end-to-end deadline or SLA. No private marker, digest or model bytes appeared in the public result. The original PG revision and MinIO object bytes matched exactly afterward. Ordinary overload, unknown transport failure, malformed responses and mutation-owned cut steps are not retried.

The paired mitigation detects and safely handles a demonstrated precompute transfer corruption. It does not establish or eliminate the underlying transport cause, nor guarantee recovery from repeated corruption. Keep independent transport diagnosis and capacity gates separate from application integrity/retry verification.
