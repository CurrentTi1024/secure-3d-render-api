# Workshop browser staging integration

Validated source snapshots:
- API: `fded3adfc36d58f1ba78b9134ce6a0658548b8ae` integrated staging checkout.
- Frontend: `ef653adb8fab13654acddca8ab23d5a1980d9a91`, queue-stage Vite mode.

Running the harness requires Node.js, an installed frontend checkout (Vite and playwright-core),
a Python environment with API dependencies including boto3 for the preview module, embedded-postgres
installed separately, and a local Chromium executable. The script starts and stops a disposable
loopback database/API/Vite, applies the real Alembic migrations, and opens headless Chromium.
No Playwright route overrides are used. Set environment variables:

```sh
WORKSHOP_TEST_API=/absolute/api/checkout \
WORKSHOP_TEST_FE=/absolute/frontend/checkout \
WORKSHOP_TEST_PYTHON=/absolute/venv/bin/python \
WORKSHOP_EMBEDDED_PG=/absolute/node_modules/embedded-postgres/dist/index.js \
WORKSHOP_CHROMIUM=/absolute/chromium \
node run.mjs
```

Optional localhost port overrides: `WORKSHOP_TEST_WEB_PORT`, `WORKSHOP_TEST_API_PORT`,
`WORKSHOP_TEST_DB_PORT`. Use ports not occupied by other software.
Test identity claims are fixed in the fixture process, not supplied by request headers.
Provider terminal transitions are seeded locally. The real preview API is exercised using
valid synthetic PNG bytes returned by a test-only private object reader, not live MinIO.
This is not a deployment command or a proof of official SSO, external provider, MinIO
authorization, Kubernetes ingress, or Render integration.

## Real GLB surface-prism acceptance (optional Chromium)

The API release gate automatically runs the native V2 surface-prism test with the same
disposable PostgreSQL, MinIO and private Render endpoints as the other release tests.
It independently checks six orthographic mappings, all shape families and depth modes,
rejection/authorization fences, geometric area change, seven PNG and GLB storage hashes,
concurrent receipt application and immutable assembly references. The default feature flag
remains off outside this native test. No production bucket or database may be used.

The existing browser fixture also supports V2 via a synthetic six-color box; set
`WORKSHOP_CUT_BROWSER_PRISM=1`. It creates real generated-model records, uses real native
Render and MinIO and provides a test-only member identity. This is not a deployed identity
provider. Run using the API and FE feature checkouts and the pinned Render checkout from
the API workflow; provision unique disposable loopback PG16, MinIO and Render first, with
`GLB_SURFACE_EDIT=1` on private Render and its normal worker token. Set the six standard
`WORKSHOP_V23_TEST_*` variables listed in the API release workflow. The fixture requires a
fresh database (apply real Alembic first) and a new private JSON path:

```sh
export WORKSHOP_CUT_BROWSER_DSN="<disposable PostgreSQL DSN, postgresql://>"
export WORKSHOP_MIGRATION_DATABASE_URL="$WORKSHOP_CUT_BROWSER_DSN"
export WORKSHOP_MIGRATION_LOCAL_PLAINTEXT=1
export WORKSHOP_CUT_DISPOSABLE=1
export WORKSHOP_CUT_BROWSER_PRISM=1
# Create an isolated temporary directory and use an absent file inside it.
export WORKSHOP_CUT_BROWSER_FIXTURE_JSON="$QA_TEMP/private-fixture.json"
python -m alembic upgrade head
python tests/browser/surface_cut_fixture.py
```

Use a PostgreSQL DSN with scheme `postgresql://` for the browser fixture (psycopg), rather
than the release gate's `postgresql+asyncpg://`; pass the same disposable credentials.
In a second shell run the frontend real harness documented in its
`tests/e2e/surface-prism-real.md`, then stop the fixture process, remove the private
JSON and dispose of only the test-owned services. Never commit private fixture JSON
or logs containing credentials. Test evidence includes screenshots and sanitized metrics only.
