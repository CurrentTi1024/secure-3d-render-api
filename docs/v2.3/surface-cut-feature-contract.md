# Optional GLB surface-window editing (independent feature branch)

**Disabled by default; do not enable in PROD yet.** The normal V2.3 API/PG documents remain the baseline contract. This is an additive feature-branch supplement for static GLB open-surface rectangular clipping only, not arbitrary solid Boolean subtraction, URDF editing, downloads, or a replacement for CAD. Enable API only with WORKSHOP_SURFACE_EDIT=1 and matching private Linux Render GLB_SURFACE_EDIT=1. Existing API convention is POST /api/v1/{feature}/{action}; no alternate route alias. Existing code/message/data response envelope, Axios business warnings, HTTP transport errors unchanged.

## Browser contract

Every request uses verified existing Authorization bearer, optional X-Workspace-Id (identity adapter resolves authoritative team), same-origin JSON POST. All responses have private,no-store and nosniff. Authentication is reverified after slow native/object IO. Own-team members may edit; verified official Admin may edit an explicitly selected active foreign workspace, using the same shared fresh_identity and recheck_workspace rules as other editor operations. Unselected Admin, unauthorised member and non-member judge cannot operate foreign assets. Every preview and ledger entry records the actual actor NT, never an impersonated team member; cross-team registration remains prohibited.

- POST /api/v1/access/context: additive data.features.surfaceCut boolean (false unless feature and active workspace write permission).
- POST /api/v1/editor/surface-cut-capability: body {assetId: UUID, expectedRevision: integer}. data {enabled:false} on disabled or unsupported editable model/Render gate. Otherwise {enabled:true,boundsMinM:[x,y,z],boundsMaxM:[x,y,z]}; exact validated authored-model vertex bounds from private Render (metres, Y up). Never infer these from calibrated editor dimensions. Caller must preserve precision and select a valid 3D cutter; capability is preflight, not a guarantee all cuts succeed.
- POST /api/v1/editor/surface-cut-preview: body {assetId,expectedRevision,cutterMinM:[x,y,z],cutterMaxM:[x,y,z],view:"front"|"back"|"left"|"right"|"top"|"bottom"|"iso"}. ISO is review-only, retaining the exact same cutter and deterministic digest. All numeric coordinates within ±20 m, box extent at least 0.1 mm per axis. data {previewId: UUID,assetId,revision,sourceFaces,resultFaces,view,sourcePreviewPng: base64 original same-camera 1000x700 PNG,previewPng: base64 derived same-camera 1000x700 PNG,expiresAt: UTC RFC3339,anchorCompensationM:[x,y,z]}. Both PNGs are mandatory; each <=3 MiB, combined <=3.5 MiB decoded, private JSON <=5 MiB; no source or derived GLB, URL, object key, private digest or worker token exposed.
- POST /api/v1/editor/surface-cut-cancel: body {assetId,expectedRevision,previewId}; data {cancelled:true}. Idempotently deletes only own matching unconsumed receipt. Does not cancel an already claimed authoritative save.
- POST /api/v1/editor/surface-cut-apply: body {assetId,expectedRevision,previewId,requestId: UUID}. data {id:assetId,revision:newRevision}. Explicit confirmation. The same requestId with exact same actor, asset and request fingerprint replays the committed revision even after receipt expiration. Different input with the same requestId, stale revision, expired/cancelled/superseded draft, duplicate in-progress save are 409 business errors; refresh the asset. Unsupported geometry/cut is 422, missing asset 404; 503 on Render capacity/availability, 502 on malformed private responses. A transport/lost response is ambiguous: refresh first, never silently issue another requestId. An exact prior committed request can be replayed while asset and current workspace write authority remain available.

Only current saved workspace-owned editable SINGLE GLB from AI/upload, unit scale, no joint presets/assembly dependencies/auxiliary files or published reference. Static limits from Render: source <=10k triangles, derivative <=100k, both <=32 MiB, texture <=4M pixels. The initial product subset rejects any nonzero anchor shift greater than 1e-8 m to avoid moving placement; cuts must preserve the model origin. Existing saved assembly pins reference immutable historical component bytes and are not changed, while current editable single asset advances revision. No new user-visible versions or geometry download. UI must disclose open-surface behavior and use preview → explicitly apply → reload current saved revision; do not offer hollow solid editing.

## PG migration and authorization

New additive Alembic head 0004_surface_cut_intents follows 0003_legacy_cutover_guard. The only new table is ephemeral, excluded from historical-business reconciliation counts (but required by exact schema readiness). It stores no PNG/GLB. One active receipt per actor/workspace, replacing earlier previews including other tabs; expires in 5 minutes under PG clock. Image worker maintenance deletes up to 64 expired receipts per tick using SKIP LOCKED; no object operations. Applying under source asset lock additionally consumes the receipt and claims existing asset_write_ops row in the same PG transaction; expired or concurrent cancellation never becomes an authorized write. Durable execution ledger, not the ephemeral receipt, handles commit replay/recovery.

~~~mermaid
erDiagram
  TEAM_WORKSPACES ||--o{ ASSETS : owns
  TEAM_WORKSPACES ||--o{ SURFACE_CUT_INTENTS : scopes
  ASSETS ||--o{ SURFACE_CUT_INTENTS : "bound source revision"
  ASSETS ||--o{ ASSET_WRITE_OPS : "atomic replacement ledger"
  SURFACE_CUT_INTENTS {
    uuid id PK
    uuid workspace_id FK
    uuid asset_id FK
    text actor_nt
    bigint source_revision
    text source_sha
    text derived_sha
    jsonb recipe
    int result_faces
    timestamptz created_at
    timestamptz expires_at
  }
~~~

~~~mermaid
sequenceDiagram
  participant B as Browser (PNG only)
  participant A as API (verified identity)
  participant P as PostgreSQL
  participant S as MinIO
  participant R as Private Render
  B->>A: capability / preview (asset + revision + cutter)
  A->>P: verify workspace and saved editable asset
  A->>S: verified current source bytes
  A->>R: private capability / preview
  R-->>A: exact bounds or PNG + derivative digest
  A->>P: reverify identity and source revision, replace expiring intent
  A-->>B: bounded PNG + opaque preview ID
  B->>A: explicit apply (preview ID + request ID)
  A->>P: lock asset, verify receipt, claim write op + consume intent
  A->>S: read same source with SHA verification
  A->>R: deterministic derive (server-held recipe + expected SHA)
  R-->>A: private derivative bytes, verified headers/body digest
  A->>R: exact six derived preview PNGs
  A->>S: immutable candidate operation prefix, verify model+six PNGs
  A->>P: fresh identity + source CAS + lease fence
  Note over P: update same asset pointer/revision and durable done receipt atomically
  A-->>B: new revision (no GLB)
  Note over S,P: prior object retirement via existing GC only when unreachable
~~~

The API never locks PG during object or native HTTP IO. A per-process bounded two-request cut admission (one-second wait) prevents unbounded raw/PNG accumulation, and cancellation waits for the actual blocking private HTTP call before releasing admission, while native Render's one slot/child limits enforce further capacity. Commit candidates reuse the existing asset_write_ops lease/prefix and _write_set verification; final transaction updates same asset model, six PNG manifest, native dimensions and exact triangle stats. Terminal failures before a possible commit are fenced failed; existing GC retires only the operation prefix after grace. Ambiguous commit failures never delete the candidate; existing lease recovery/sweeper and durable replay determine outcome. No asset overwrite in place across a partial multi-object write. Old saved assembly dependency pins remain independently copied, verified immutable files.

### Deployment and rollback (branch only)

- Independently install Alembic 0004 migration using migration principal and backup; upgrade existing 0003 or fresh database. Exact head change means coordinate API/Workers, not a mixed-schema rolling deployment. Update reviewed legacy evidence migration head if real legacy data exists; ephemeral intent counts intentionally do not participate.
- Explicit new least-privilege grants after migration using actual approved production DB roles (no guessing):
  GRANT SELECT,INSERT,UPDATE,DELETE ON workshop.surface_cut_intents TO api_role;
  GRANT SELECT,DELETE ON workshop.surface_cut_intents TO image_worker_role;
  Existing API/worker table grants remain required for asset-write ledger and GC.
- Disable preview/apply first, drain writes and/or confirm active asset_write_ops resolved before downgrade to 0003; dropping ephemeral table invalidates outstanding drafts only. Committed asset change/MinIO data remains, not undone by schema rollback. Keep source baseline release unchanged until feature-specific validation accepted.
- Production needs actual AI Fab corpus, topology compatibility, target IAM/TLS/SSO and long/concurrent CPU/IO tests, browser verification, and explicit feature go/no-go. The Manifold solid-subtraction study is not exposed here.

## Verification (local disposable only)

Ruff check src/tests; 26 targeted contract tests; actual composed PG/MinIO/Render and full baseline release suite. See test_v23_composed_e2e.py with WORKSHOP_GLBCUT_E2E=1 and test_surface_cut_contract.py; actual loopback services required. Branch release runner includes the 26 transport/validation/cancellation tests; enable WORKSHOP_GLBCUT_E2E=1 against matching study Render for feature-specific real IO. Additional migration test validates 0003 -> 0004 -> 0003 -> 0004 preserving pre-existing workspace row. Uses synthetic box only, no company's data. Final 2026-12-23 actual results: 26/26 contract tests in 1.14s; 46/46 targeted real IO and PG schema tests in 41.71s; 55/55 baseline release gates in 100.88s. The final targeted suite asserts exact same derived digest for front versus ISO, different original/derived RGB pixels in ISO, concurrent same-request apply with one committed revision, stale/cancelled/peer/cross-team/expired/superseded intents, injected pre-commit 503 leaving original authoritative revision unchanged, expiry GC, old and new MinIO SHA, and immutable saved assembly pins. Actual final Chromium production build with separately provisioned synthetic fixture confirmed paired PNG review, no model downloads, 17 authenticated POST requests, 12 to 20 faces and revision 0 to 1. Both fixture runs cleaned up. See surface-cut-api-verification-20261223.json for exact run context.

## Additional independent review: protected raster framing (2026-12-23)

Pillow verify/load alone accepted a syntactically valid PNG with arbitrary bytes
after IEND, PNG text metadata, and extraneous data after the IDAT zlib stream.
The paired cut endpoint would forward those unchanged. A derived six-view set
could likewise be stored before later authenticated preview delivery. Reject both
paths before recording a preview receipt or uploading a candidate manifest.

The dedicated cut transport now accepts only the exact fresh, noninterlaced
8-bit RGB/RGBA raster emitted by VTK/Pillow: IHDR, contiguous nonempty IDAT chunks,
IEND at the exact file end; canonical base64, per-chunk CRC and maximum 128
chunks, exact expected dimensions (1000x700 paired PNG and 512x360 saved six),
bounded zlib decompression to the expected filtered raster, valid row filters,
single complete zlib stream, no unused/trailing compressed bytes and no
ancillary chunks. Existing 3 MiB individual, 3.5 MiB paired and 5 MiB private JSON
limits remain. Original accepted PNG bytes are unchanged; malformed images return
HTTP 502. Both actual client and injected client output is rechecked. Expensive
PNG decoding and derivative hashing remain in the bounded native-call thread.
For apply, all six PNGs are checked before the first candidate object write;
a rejected renderer response marks the claimed operation failed without publishing.

This prevents obvious non-raster payloads and metadata transport, not malicious
pixel steganography or a compromised Render process. The feature remains disabled.
Any new renderer encoder adding legitimate optional chunks or changing dimensions
must be reviewed and tested before expanding this strict contract. Existing non-cut
PNG APIs are unchanged; their policy should be audited separately. No private
geometry or real company infrastructure was used in this review.

### API route convention clarification (no migration)

The user's later explicit API clarification on 2026-12-22 (16:45 UTC) specifies
/api/v1/{module}/{function}, superseding the earlier order in the old
architecture note. This matches Main's V2.3 public boundary, platform route CSV,
Image2CAD V2.3 contract, Axios base URL, private Render V2.3 client, and all four
cut endpoints. Older architecture documentation is corrected accordingly.
No URL alias, route migration, endpoint count change, or client change is needed.

Reconstructed Windows isolated candidate validation (same approved local pinned
Python 3.12 dependencies, SQLAlchemy 2.0.59, FastAPI 0.168.4, Pillow 13.0.0):
114 passed / 2 intentionally skipped external-service cases across the surface
cut, private Render client, boundary/storage and display contract suites in
8.28 seconds (59 surface-cut test cases). Ruff src/tests passed; 146 Image2CAD
reference contract assertions passed. New ASGI HTTP tests use DB/storage doubles
and demonstrate rejected paired preview does not issue receipt and rejected six
preview set does not write storage or update the model. Existing real synthetic
OSMesa before/after golden files from 441677b are preserved and accepted exactly.
Six-view acceptance also uses fresh high-entropy RGBA Pillow capture-format
fixtures; historical cloud EGL VTK six raster compatibility was observed before
that cloud scratch environment reset, but its golden bytes were lost. No new real
PG/MinIO/Render integration or production load tests were run in this review.
### Subsequent exact cross-repository real-service regression

API bd175c40af160e4605c6f2109a1caa02b3431e33 and private Render
ef792072057604b7f0d7788a291e022ad7b2ca1f were exercised together using disposable
Windows-hosted Linux Docker PostgreSQL, MinIO and CPU VTK (Render 1 CPU/2 GiB,
standard 10k source-face profile; dense profile not enabled). The full
verify-v23-release.py acceptance suite with WORKSHOP_GLBCUT_E2E=1 produced
**114 passed, zero skipped in 103.20 seconds**. Actual composed cut tests include
paired same-camera PNGs, strict source/result decoding, derived six-view storage,
protected authorization, stale/cancelled/peer/cross-team/expired receipt
rejection, duplicate apply, fenced failure and revision/MinIO/pinned assembly
checks, and migration upgrade/rollback tests. The first wrapper then failed
printing a Windows GBK warning after the successful suite; release.log retained
the complete pytest result and exact labeled containers were removed. It was
not reported as an integration test failure. A separate fresh tiny browser
fixture was used subsequently.

The same API also accepted all six actual Render security-study PNGs and both
synthetic dense-study PNG pairs byte-for-byte; six golden images now retained
under tests/fixtures/surface-cut-png-golden. The product surface API remains
10k and disabled by default; this raster compatibility check does not enable or
qualify dense editing. No real company upstream, SSO, target K8s or PROD
deployment was tested.

The subsequent actual Edge Chromium test used reviewed UI bbd9928 plus strengthened
test-only commit 53c0e33, against the exact API/Render above. It verified distinct
same-camera 1000x700 source/result PNGs (16,729 / 16,967 bytes), exact DOM raster
bytes, 12 to 20 triangles, revision 0 to 1, 17 authenticated POST requests, no
browser exceptions, model download requests or external HTTP origins. The same
Linux container verified the negative output symlink/hardlink/FIFO and directory-FD
replacement guard. Tiny browser fixture peak Render memory 295,006,208 bytes
(281.34 MiB), 4.329 CPU-core seconds total; no OOM/kill/restart. This is not a
capacity benchmark. Both unique-run fixture container sets were removed with
their anonymous volumes; zero matching containers, networks or volumes remained.
See surface-cut-cross-review-verification-20261223.json for sanitized evidence.

The six newly tracked actual VTK golden images and previous paired golden images
were tested together: 2 passed, 58 deselected. These fixture-only changes after
the 114-test integration run do not alter API runtime code.

## Admin policy alignment (independent candidate, 2026-12-23)

Merged main `b9185d486622589c46c14cc930a0bb7c2f833de9` into this feature after the previously validated API review `998f010bf7a0a36e183766ff09749c73ad5eab4c`. One merge conflict was the historical authorization sentence in `docs/postgresql-job-architecture.zh-TW.md`; the newly approved explicit cross-team Admin policy prevails. The surface cut runtime is unchanged: initial and final checks use the shared official identity adapter, live roster and current Admin observation. Saved asset queries retain the selected workspace predicate and its official team storage namespace. Rendering, cut TTL, actor-scoped receipts, write fencing, strict PNG checks and immutable assembly pins are unchanged. Feature remains default-off; Admin never submits another team's registration.

New tests exercise the actual ASGI endpoints, shared identity adapter and `recheck_workspace` with SQL/object/Render doubles: own member and two delegated Admin contexts successfully preview and apply, an unselected Admin, foreign ordinary member and judge are denied, role revocation during native preview creates no receipt, and revocation after staging derivative bytes marks the fenced operation failed without advancing the asset pointer. The staged objects are eligible for the existing cleanup path. Targeted surface-cut + Admin policy suite: 72 passed; this is not new real PostgreSQL/MinIO/VTK evidence. Prior independent real-stack evidence above remains historical, and merged candidate requires a fresh integrated gate before release approval.
Private file ingress integrity alignment: each capability, preview and derive request sends the shared per-part X-Render-Asset-Sha256 and X-Render-Asset-Bytes headers computed on immutable source bytes, with the original GLB MIME. The recipe source digest is matched against the same computed header. The normal six-preview call also uses this shared helper. Added exact wire assertions; 87 focused cut, sender and Admin tests pass. Requires matching Render feature branch before enabled integration; remains disabled by default.

Private recovery alignment: surface capability, preview and derive use their separate no-retry private transport; apply-owned six-view preview now explicitly sets allow_integrity_retry=False, not sent as Render JSON option. Therefore an authoritative cut attempt is never automatically replayed by the new ordinary stateless Render integrity-retry helper; the existing durable write ledger and receipt/fence semantics remain authoritative.
