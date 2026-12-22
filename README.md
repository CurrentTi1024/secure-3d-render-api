# Robotic Workshop API · V2.3

> Production-oriented local release candidate. **Do not deploy or merge main until the release gates in the verification document pass.** The older `workshop_api.main:app` and phase-one modules are historical compatibility fixtures, not production entry points.

## Architecture and current contracts

- [Seven AP architecture (PNG/SVG, Mermaid)](docs/v2.3/workshop-seven-ap-architecture.md)
- [Image2CAD V2.3, 14 POST](docs/v2.3/Image2CAD_API_v2.3.md) · [OpenAPI](docs/v2.3/Image2CAD_API_v2.3.openapi.json)
- [Platform/Render V2.3](docs/v2.3/workshop-platform-api-v2.3.md) · [route matrix](docs/v2.3/workshop-platform-routes-v2.3.csv)
- [PostgreSQL ERD, Job state machine](docs/v2.3/workshop-pg-v2.3.md) · [frozen reference DDL](docs/v2.3/workshop-schema-v2.3.sql)
- [Architecture-to-implementation review](docs/v2.3/architecture-conformance-v2.3.md)
- [Verification and release gates](docs/v2.3/implementation-verification-v2.3.md) · [Deployment](deploy/v2.3/README.md)

## Production commands

Python 3.12, install pinned direct dependencies with `python -m pip install -r requirements.txt`. Use a verified PostgreSQL TLS endpoint, private MinIO HTTPS endpoint and a deployment-owned official identity adapter. Legacy demo mode is not enabled for this application.

```bash
# Single authorized migration principal; backup/legacy inventory checked first.
python -m alembic upgrade head
python -m workshop_api.v23_preflight
# Verified official roster ingestion, never inferred from browser claims.
python -m workshop_api.v23_roster_sync
# First-party HTTP backend
python -m uvicorn workshop_api.v23_bootstrap:create_app --factory --host 0.0.0.0 --port 8000
# Independent worker processes/containers, deployed with API as three containers per Pod.
python -m workshop_api.v23_bootstrap --scope image_video
python -m workshop_api.v23_bootstrap --scope text
```

Set `PYTHONPATH=src` for checkout execution or install the package. See deployment README for environment names and trust boundaries. Text generation is disabled unless the real Text2CAD provider adapter is configured. Do not enable durable Image2CAD replay until confirmed by the upstream owner. The production app checks schema head `0003_legacy_cutover_guard`; it does not run schema migrations at startup.

### Build and verification

```bash
docker build -t workshop-api:v2.3-local .
python -m pip install '.[test]'
python -m pytest -q tests/test_v23_boundary_storage.py
```

Run `python scripts/verify-v23-release.py` for the full real local suite. Real integration tests are opt-in against **disposable loopback only**. Use the explicit `WORKSHOP_V23_TEST_*` and `WORKSHOP_PLATFORM_TEST_*` environment variables in the test files; never point these tests to a real workshop database or bucket. See verification MD for exact environment, counts and covered cases.

### Repository structure

```
src/workshop_api/
  v23_bootstrap.py           Explicit API/Worker composition
  v23_app.py                 POST/Bearer/response/request limits
  v23_roster_sync.py         Official roster sync and admin audit
  v23_preflight.py           Fail-closed legacy cutover inventory
  v23_generation*.py         Job, input/codec, routes, worker/provider
  v23_platform/              Identity, assets/config/library/editor/GC
  v23_storage.py             Private atomic immutable S3, readback, bounded GC listing
  db.py                      Async PostgreSQL pool and readiness
  render_client_v1.py        Private sync Render client (canonical V2.3 mode)
migrations/                  Frozen Alembic revisions
docs/v2.3/                   Current API/PG and architecture
deploy/v2.3/                 Example 4-Pod / 3-container Deployment
tests/test_v23_*.py          V2.3 tests
```

Former implementations of project JSON, early demo routes, old generation and phase-one tables are retained for historical regression/legacy inventory only. V2.3's production app does not mount those routes or use those tables. An existing legacy `projects` installation must be explicitly inventoried and mapped before switching traffic, or confirmed empty; do not interpret a successful schema migration as business data migration.
