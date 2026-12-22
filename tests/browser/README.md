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
