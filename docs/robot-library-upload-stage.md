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
