# Native Workbench browser fixture — PostgreSQL 0014

This fixture is for a disposable local test only. It exercises the actual
Workbench HTTP routes, Alembic 0014 / PostgreSQL, private Render VTK and the
configured S3-compatible HTTP service. Never use a company or production
database, endpoint or bucket. S3 compatibility emulators are acceptable for
local development but must not be reported as native MinIO acceptance.

Install API runtime dependencies and pressure-fixture packages
`trimesh numpy Pillow py7zr psutil`; install Vite, playwright-core and Chromium
for the frontend. Provision a disposable PostgreSQL database and actual Render
service plus disposable S3-compatible storage on loopback. Apply migrations:

```sh
export WORKSHOP_STAGE4_DISPOSABLE=1
export WORKSHOP_STAGE4_BROWSER_DSN=postgresql://fixture@127.0.0.1:54329/postgres
export WORKSHOP_MIGRATION_DATABASE_URL="$WORKSHOP_STAGE4_BROWSER_DSN"
export WORKSHOP_MIGRATION_LOCAL_PLAINTEXT=1
export WORKSHOP_V23_TEST_S3_ENDPOINT=http://127.0.0.1:59000
export WORKSHOP_V23_TEST_S3_USER=fixture-user
export WORKSHOP_V23_TEST_S3_PASSWORD=fixture-password
export WORKSHOP_V23_TEST_RENDER_URL=http://127.0.0.1:58000
export WORKSHOP_V23_TEST_RENDER_TOKEN=replace-with-test-only-key
export WORKSHOP_V24_STAGE4_BROWSER_FIXTURE=/absolute/new/private-fixture.json
export WORKSHOP_API_PORT=54814
export WORKSHOP_V23_BROWSER_PORT=54815
python -m alembic upgrade head
PYTHONPATH=src python tests/browser/stage4_fixture.py
```

The fixture uses synthetic server-side identity with two test-only tokens and
the authoritative team_id schema. It creates an isolated random bucket, actual
published Robot Library assets `Browser Arm` (GLB visual + STL collision ZIP,
articulated links) and `Browser Gripper` (primitive URDF) via real Workbench
upload and visibility endpoints. Optional `WORKSHOP_STAGE4_SEED_TEAM=1` adds
team GLB, URDF ZIP and saved assembly through real API routes; omit it when the
browser test creates its own team models. The private fixture JSON is written
only when models are ready, with apiPort/webPort, tokens, scoped teamId,
catalog vendor/category and actual asset IDs. It must not already exist.

Run the frontend native browser harness with the fixture's values:

```sh
WORKSHOP_V23_BROWSER_FIXTURE=1 \
WORKSHOP_V23_BROWSER_TOKEN='<fixture memberToken>' \
WORKSHOP_API_PORT=54814 \
WORKSHOP_V23_BROWSER_PORT=54815 \
WORKSHOP_CHROMIUM=/absolute/chromium \
WORKSHOP_NATIVE_FIXTURE_JSON=/absolute/new/private-fixture.json \
node tests/e2e/workshop-real-platform.test.mjs
```

Stop the fixture process; dispose of only test-owned database/storage/Render
services and remove private fixture JSON/logs. For shell sandboxes enforcing
per-command localhost networks, launch all test-owned services, the API fixture
and Chromium harness in the same process group. This fixture is not a
production auth or external AI provider integration.

The old `surface_cut_fixture.py` was retired because it depended on missing
legacy helpers and removed database columns. Surface-cut functionality itself
is not retired: current stateless preview token and exact-key writes have their
own API boundary tests, and native Render geometry tests remain independent.
A new generated-result fixture should seed via the current V2.4 claim/callback
contract before a dedicated real surface-cut browser acceptance. Do not silently
substitute imported GLB for authenticated Image/Video-to-CAD provenance.
