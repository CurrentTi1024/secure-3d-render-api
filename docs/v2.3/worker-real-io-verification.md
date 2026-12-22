# Independent Image2CAD worker real-I/O verification

Test: `tests/test_v23_worker_real_io.py`. A synthetic producer implements only
the private POST execute/receipt contract and generates deterministic fixture
GLB/PNG bytes. This is not a real AI model or a claim about the actual upstream.

Reproduce with disposable PostgreSQL 16 and MinIO bound only to loopback, using
separate test credentials. Set these environment variables and run:

- WORKSHOP_V23_REAL_IO_DSN (explicit PostgreSQL loopback host/port)
- WORKSHOP_V23_REAL_IO_S3 (explicit MinIO HTTP loopback host/port)
- WORKSHOP_V23_REAL_IO_ACCESS_KEY
- WORKSHOP_V23_REAL_IO_SECRET_KEY

```shell
python -m pytest -q tests/test_v23_worker_real_io.py
```

The test makes and migrates a uniquely named database and creates a uniquely
named private bucket. It removes only those exact resources afterwards.
Producer HTTP is a real ephemeral loopback listener; PostgreSQL and S3 clients
use the production implementations with explicitly local plaintext mode.
No Render object or service is instantiated. Production TLS was independently
verified in the Linux deployment smoke; this test is not a TLS test.
The test advances only its own job's next-poll timestamp rather than sleeping
for real production poll intervals.

## Actual verification

Windows Python 3.12, SQLAlchemy 2.0.59, disposable PostgreSQL 16 and MinIO
Docker containers, private ephemeral HTTP producer: **1 passed in 3.88s**.
Ruff format/check succeeded. Verified:

- Real input bytes are stored and the independent producer retrieves both source
  and selection objects from MinIO, checking their SHA-256.
- Browser submission idempotency and workspace isolation.
- Execute transport failure, unknown receipt, exact-payload replay with the same
  execution UUID, only one accepted producer ledger entry.
- Running retains the AI permit; delivering releases it, final successful delivery
  does not double-release.
- Actual producer writes original GLB and six PNGs into assigned MinIO keys.
  Worker validates all seven objects and publishes the PG asset only afterwards.
- Six previews served through the protected browser route; save decision and
  duplicate decision replay; source input cleanup.
- Confirmed failed upstream attempt; retry on the same job with a new attempt,
  duplicate retry idempotency, and successful delivery for the replacement attempt.
- Injected Authorization, Cookie, X-Workspace-Id, X-Workshop and
  Proxy-Authorization headers do not reach private producer requests.

The true company's AI endpoint, durability guarantees across upstream process
restarts, 2–6 minute inference latency, and production rate limits remain
external validation gates; synthetic local receipt timing does not certify them.
