# V2.4 Compose local end-to-end acceptance · 2026-12-24

**Result:** PASS on two disposable isolated configurations. This proves the actual V2.4 browser ⇄ gateway ⇄ API ⇄ the two independent Worker processes ⇄ PostgreSQL/MinIO/Render contracts agree. Synthetic upstreams supply deterministic geometry and masks; this is not qualification of the real AI providers, company SSO, company networks/TLS, or K8s deployment.

## Executed evidence

| Configuration | Actual deployment | Browser requests | Result |
|---|---|---:|---|
| Local storage | All five application services + PostgreSQL 16 + MinIO + completed one-shot Alembic/fixture bootstrap + two private synthetic providers | 82 canonical same-origin POST | 12 checkpoints, 29.149 s, PASS |
| External storage stand-ins | Five application services + two private synthetic providers; separate PostgreSQL and MinIO containers managed outside application Compose, exact same application images, no Compose PG/MinIO services started | 93 canonical same-origin POST | 13 checkpoints, 30.776 s, PASS |
| Accepted receipt replay | Actual external-mode API; previously saved browser Text request replayed with original durable requestId and original payload | Same job ID and exactly one matching job | PASS |

Both product runs used actual Chromium at the Windows host RFC1918 LAN IP, not a Vite proxy or mocked browser response. The public URL used a narrow, opt-in **synthetic-only** Windows TCP relay to the Docker Web port because Docker Desktop's direct published LAN bind was unreachable (loopback health worked, direct LAN IP timed out). The relay verified gateway liveness and explicit synthetic marker before binding the specified LAN IP. No firewall settings were modified. Another physical LAN device was not independently tested. Both disposable projects, volumes, networks, and relay listeners were removed after acceptance; tested URLs are not a continuously running service.

All successful tests: no page JavaScript errors, no model/ZIP/octet-stream binary delivered to browser, no off-origin browser API requests; anonymous API calls rejected and private callback, generation and Render routes not exposed by Web gateway. No actual corporate credentials or files were used.

### Matrix

- Explicit synthetic nonadministrator login accepts only the configured random token, memory-only, reload returns login gate, no token storage; native application identity adapter + PG roster used.
- Text Prompt Check rejects poor prompt, shows editable feedback and reduced-motion-supported animation, no Job on rejection; detailed prompt queues fixed URDF ZIP; actual text Worker callback and durable receipt produce seven PNG views; protected preview/save; real VTK Render hinge pose, overwrite.
- Actual browser upload + SHA-256 on nonsecure LAN, segmented synthetic image, image/video Worker executes callback/receipt; seven PNG views, GLB model dimensions edited and saved with real VTK Render.
- Chromium MP4 upload and frame capture, real FFprobe timing and matching 20 frames, 16 selected masks, stale mask revision rejected, worker callback, seven previews, discard.
- Mixed generated GLB + URDF assembly saved and reopened via native Render, real PG/MinIO storage.
- Synthetic Text provider fails first execution, durable retry uses same Job ID and increments attempt to 2; exact retry replay returns same attempt. Accepted browser Text request exact replay independently returned same job and one list record.
- External-mode extra regression: actual browser-authored GLB import and seven previews, soft deletion hides asset and denies preview, library list/facets shape and denial of unlisted models for member. No unauthorized admin upload; earlier native suite covers admin behavior.

### Real cross-repo defects found and fixed

1. HTTP LAN browsers lack `crypto.randomUUID` and `crypto.subtle` on insecure contexts: cryptographic UUID fallback uses `getRandomValues` and audited SHA-256 implementation, no Math.random.
2. Nginx BusyBox health probe `localhost` resolves IPv6 although listener is IPv4; corrected internal health probe only.
3. Browser actual `selection` application/json Blob carries multipart filename, old API parser rejected it. Accepted only JSON selection metadata, ignoring untrusted filename; other metadata filename restrictions, duplicate, bounds and schema retained. Regression test exercises real browser encoding.
4. API LAN origin is accepted only in explicit synthetic fixture mode; production HTTPS remains required. Public and bind addresses are distinct.

### Environment / image fidelity

Windows Docker Desktop Linux engine 29.6.2, Compose 5.3.1, 12 logical CPUs, 16.67 GB Docker VM. CPU Render 1 CPU / 2 GiB, no GPU. Actual Web built with default Node 24 Bookworm Slim, runtime Nginx 1.28 Alpine; cached Node 22 build also verified before final default build. PG image `postgres:16` digest `sha256:a58e0deb74f7f4e9241cabc21dc18b9ba9d1e6d311fe099edbfd52fc8692c811`. Exact official MinIO release image pull failed with registry HTTP 401. Used local actual MinIO source-built `workshop-v2-minio:2025-10-15`, binary identifies DEVELOPMENT.GOGET / go1.24.13, digest `sha256:c2b6f65ddd3b4e7fd89c180a9fbbbe5f14848fb8864ac68c74f4033e68b84231`. Real S3 protocol was verified but not exact official release identity. Current company external-store template excludes both storage and fixture profiles (exactly five application services) and requires external TLS and deployment identity; no real company store was contacted.

Latest local-tested app images at build time: API manifest `sha256:ba07fd9b38f83113f14e9d24f6602392e55f454778279b56f645f18c32703d7f`, Render manifest `sha256:324ce460d8b5fcedcac9ff4af86a7ed2cafb6cd872c2520b9e8d5f4ab483edb4`, Web manifest `sha256:90a8764dd818653da83bcf1aa7cd9dca8e045028000ae6746ee61bd3601e89a3`. These are local built images, not pushed image tags.

## Reproduction

See the deployment Compose guide and `tests/compose/acceptance.mjs` for complete executable test. Supply `WORKSHOP_COMPOSE_FIXTURE=1`, `WORKSHOP_E2E_ORIGIN` (actual configured private LAN HTTP origin), `WORKSHOP_FIXTURE_TOKEN` (random synthetic fixture token, separately supplied), `WORKSHOP_E2E_FRONTEND` (frontend checkout with playwright-core installed), `WORKSHOP_E2E_VIDEO` (synthetic MP4 path, e.g. generate 20 frames at 25fps in API container via FFmpeg), optional `WORKSHOP_E2E_REPORT` and `WORKSHOP_E2E_SCREENSHOT`. Do not target production/company. The helper `tests/compose/windows-fixture-lan-relay.mjs` is optional only for Windows desktop whose Docker published port cannot reach its LAN IP; never use with nonfixture credentials. The harness includes the exact accepted-Text replay assertion for future reruns (separately executed on the successful external stack during this run).

These timings represent small deterministic synthetic inputs and not provider latency, service throughput, or production SLA. Review the independent native and browser regression gates and deployment runbook before deploying real service integrations.

### Final independent full API regression

After both Compose projects/relays were removed, the exact API source `835eaf990617b1c381412788a5ed64d2aacae221` and Render `4203b0395da4cfd77d0b68c301ebdcf728cb8534` passed **299/299 in 190.49 seconds**, zero failures/errors/skips (one existing Starlette TestClient deprecation warning). The fresh disposable PG16/MinIO/Linux CPU VTK containers all had OOM=false and were removed. Eight new browser Blob metadata tests are included in the full gate. This is functional regression, not production capacity qualification. See [sanitized machine evidence](Workshop_V2.4_Compose_Verification_20261224.json).
