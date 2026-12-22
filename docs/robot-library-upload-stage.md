# Normalized Robot Library upload (staged, unmounted)

All operations under `POST /api/robot-library-admin/v1/` require a verified
global administrator. Upload takes multipart fields `request_id` (stable UUID
per upload), `vendor_id`, `category_id`, `model_name`, optional
`model_number` and `reference_url`, and the `model` file. User filenames
are not used as object keys. The storage origin and bucket are server-owned.
Publish and unlist each take JSON `{"id": "..."}`.

1. Verify authorized caller, model constraints and injected model validator.
2. Reserve a draft with the supplied UUID and stable metadata. Validate both
   taxonomy IDs and lock their config rows during reservation.
3. Create immutable manifest, model file and six actual PNG bytes under
   `robotic_workshop/robot_library/{vendor_slug}/{category_slug}/{id}/`.
   The manifest binds hashes of all objects, so different preview sets
   cannot mix after a partial write. Retrying identical content and metadata
   resumes; changing anything requires a fresh UUID. Same original bytes on
   a completed draft do not get rendered again. Providers must produce byte-
   reproducible preview images for recovery of incomplete uploads.
4. Record the full preview key set only after successful installation.
   An explicit Publish call, with active taxonomy checked again, is required
   before the catalog can see the draft. Unlist updates visibility only.

The injected validator must inspect exact bytes and dependencies, enforce
geometry and resource limits, and produce actual PNGs; extension, media type
and magic alone are not validators. The injected storage adapter must
perform atomic create-or-verify and never fall back to unsafe overwrite.
Production still requires official admin identity, bounded archive/Render
adapter and immutable storage adapter binding, actual GLB/URDF/ZIP/7z fixture
verification, private preview reads, plus an explicit policy to manage
incomplete drafts and orphaned files. No production route is mounted.

When composing the staged app, explicitly opt into this exact upload URL with
`enable_robot_upload=True` and mount its router. Other routes retain the
64 KiB JSON-only cap. Multipart wire verification checks the actual byte
count, content length, footer, part names/counts and header/field ceilings
before replay to FastAPI. It spools to disk and replays in 64 KiB chunks;
two concurrent uploads per app bound disk, parsing and downstream activity.
The validator still receives one complete file buffer (max 32 MiB) and an
environment-appropriate temporary disk budget and timeouts remain rollout
requirements. Storage and Render adapters are intentionally not configured.

### Real Render importer adapter (opt-in)

`RenderRobotUploadValidator(PostRenderClient(...))` uses private Render POST,
not an AI Worker. GLB is inspected and rendered directly. Standalone URDF,
ZIP and 7z are converted and inspected; the original source is used for rig
metadata and neutral articulated previews so format/dependency checks are
not replaced by an AI validator or static export. The adapter validates
all six decoded 512×360, nonempty, single-frame RGBA PNGs.

The original stays at `model.<format>` with the exact source digest. URDF
variants additionally save `render.glb` and all variants save
`render-metadata.json` with dimensions, original format and optional rig
metadata. Manifest digests cover both source and derived files. Public
catalog listings continue to expose none of these keys. No DB migration is
required because derived names are stable children of the immutable original
asset path and are verified by the manifest.

Native tests ship with a synthetic fixture generator and use only loopback
Render. Retry byte reproducibility is tested for repeated imports on the
same pinned worker; it is not guaranteed across versions or different
graphics backends. Use consistent Render workers until upload sessions drain,
or introduce immutable first-render result recovery before heterogeneous
deployment. Existing controlled fixtures/staged drafts with no derived files
cannot be advertised as proof of this native path. Actual MinIO catalog
adapter/policy, editor/preview readers, official auth and app lifecycle wiring
remain explicit release gates.

### Scoped conditional S3 binding and recovery

`bind_native_catalog(db, bucket=..., storage=RobotLibraryS3Store(...), render=...)`
binds the trusted Render client and immutable storage adapter. Use the existing
`sdk_client` for a fixed private HTTPS origin, bounded SDK timeouts and dedicated
credentials. The bucket policy must limit Put/Get to
`robotic_workshop/robot_library/*` (including the readiness marker), without
granting browser access, public ACL changes or DeleteObject to the service.

Run `await storage.assert_ready()` explicitly during staging or rollout
preflight: it installs one fixed private marker, requires a genuine 412 on
repeated conditional creation and verifies its exact bytes. It does not contact
Render. Before a draft becomes ready and before publication, the adapter streams
and verifies manifest, model, six previews and derived artifacts. Individual
GETs have byte limits and the bundle has one transport deadline; no open DB row
lock is held during readback. The manifest is created before the siblings.
Any retry with different rendered bytes fails on the manifest before creating
more siblings; keep the previous draft, use the same pinned Render for a same-
bytes retry or explicitly create a fresh upload ID, never overwrite the first
attempt's objects. Production should separately document stale-draft retention
and garbage collection.

Live test (use disposable loopback PG/S3 and Render only):
1. Run `python tests/fixtures/make_robot_catalog_render_fixtures.py <temp-dir>`
   with the Render test environment's Python. Set `WORKSHOP_CATALOG_FIXTURE_DIR`
   to that directory. The generator prints the exact digests produced; archive
   container metadata hashes may vary with the fixture build, so the test checks
   exact original bytes against each generated input, not against a prior build.
2. Set `WORKSHOP_CATALOG_RENDER_TEST_ORIGIN` / `WORKSHOP_CATALOG_RENDER_TEST_TOKEN`,
   `WORKSHOP_PHASE1_TEST_DSN`, and the existing
   `WORKSHOP_ATOMIC_STORE_TEST_{ENDPOINT,ACCESS_KEY,SECRET_KEY}`.
3. `pytest -q tests/test_robot_library_import.py tests/test_robot_library_s3.py`.
   The live test creates and removes its own randomly named bucket and database.
   Controlled SDK tests are separate, and do not count as live MinIO verification.

## Private team model import

Separately opt in to `enable_team_import=True` with
`create_team_import_router(db, service, scoped_store, reader_scope, editor_scope)`.
Use the existing normalized verified team identity adapters. Multipart POST
`/api/assets/v1/import` accepts `request_id` (UUID, keep it on network retry),
`model_name` (suffix), `kind` (`single` or `assembly`) and `model`.
The server owns the uppercase name prefix. Valid native formats are GLB, URDF,
ZIP and 7z. The validator and six-view/object contract are shared with Robot
Library, but `TeamImportS3Store` is constrained to
`robotic_workshop/workspaces/{workspaceUUID}/assets/{assetUUID}/import/`.
The `import` child distinguishes immutable originals and derivatives from other
asset namespaces. The store uses its own readiness key and IAM scope.
Verified blobs are retained privately; saved metadata becomes visible only
after all files are verified. Do not reuse an ID with different contents,
suffix, actor, classification or team. A soft-deleted import does not reappear
on retry. Only authorized viewers can POST `/api/assets/v1/import-preview`
with `{assetId,view}` for one PNG. The PNG endpoint does not serve source bytes.

An imported assembly is an **opaque model** (`source=upload,kind=assembly`
with its original format), not a normalized editable scene
(`source=assembly,kind=assembly,format=assembly_json`). No flattening, dependency
creation, geometry editing or downloadable model representation is exposed.
