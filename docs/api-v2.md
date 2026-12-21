# Workshop V2 API contract

Base path: /api. JSON success is {"code":0,"message":"Success","data":...}; a business failure returns HTTP 200 and a nonzero code with English message and null data. Check HTTP status first: failed authentication is HTTP 401; unknown routes are HTTP 404. A verified editor without the stock administrator attestation receives business code 403 for stock-admin routes. Successful image routes return image/png, not JSON. Browser mutations require X-Workshop: 1 and same-origin context. The trusted gateway must strip and replace its project, role and token headers; never expose gateway credentials to the browser.

## Catalog and import

| Request | Contract |
| --- | --- |
| GET /catalog?scope=single&page=1 | Scopes single, assembly, library, all, published; optional query, exclude, category (arm, gripper, part, quadruped, dexterous_hand, tool; registered custom categories and unclassified for library only). Results include items, total, page, pageSize (9), revision. For library only, repeated vendor parameters filter by OR, then AND with category and name before pagination. The vendors array lists all visible project vendors as {id,name}, independent of search, category, selection and page. Library models include vendor and vendorName; legacy entries without approved vendor metadata are grouped as unclassified for vendor filtering. Library entries with missing or unknown categories expose category=unclassified without changing stored data. A judge may only read published results. |
| GET /catalog/{id} | Current visible asset metadata including source, version, dimensions, locked and, if available, links and controls. |
| POST /upload | Multipart file, name, current revision, and optional kind (single or assembly). Returns {id,revision} after committing. Omitted kind retains the legacy single-model naming behavior; explicit kind uses SINGLE- or ASSEMBLY-. Accepts one GLB, a self-contained URDF, or a ZIP or 7z containing one expanded URDF and its relative dependencies, up to 32 MiB. Known file suffixes are stripped from the display name. Encrypted, split or nested 7z archives are not supported. An assembly import creates an editable one-instance assembly that pins a private component, preserves URDF joint controls, and does not infer mating constraints. The component is not a standalone catalog item. |
| POST /catalog/{id}/delete | JSON {expectedRevision,requestId}; returns {id,revision}. Removed from user-facing lists/lookup; keeps DB metadata, object bytes and pinned versions in saved assemblies. Standard library entries cannot be deleted. |
| GET /preview/{id}/{view}?v=1; GET /thumb/{id}?v=1 | Private rendered PNGs for single models and saved assemblies; six orthogonal views front/back/left/right/top/bottom plus optional iso. Pass the catalog version in the optional preview v parameter to prevent a stale view set; returns business code 409 if it no longer matches. The thumb v parameter is required. No geometry is returned. Judges can only preview published snapshots. |

### Robot Library taxonomy and first-party stock upload

- GET /library/taxonomy returns categories and vendors as ordered arrays of {id,name}, without fetching any model rows. The same arrays are included in GET /catalog?scope=library and are independent of filters or the current page. Categories list built-ins, registered custom choices (even if empty), and the read-only unclassified group. A library category filter must match one of these exact project-scoped IDs. Vendor options include registered entries and vendors from visible models.
- GET /library-admin/taxonomy?kind=vendor|category&query=... searches project options by normalized case-insensitive ID or label; returns {items:[{id,name}]}. POST /library-admin/taxonomy accepts {kind,name} and returns {id,name}. Adding the same normalized label returns the original option. New custom categories use stable custom-prefixed IDs. A new taxonomy option changes no asset or editable-draft revision.
- These admin routes require the verified editor identity plus X-Workshop-Library-Admin: 1 injected by the trusted official gateway after verifying the stock administrator. The gateway must strip client-supplied copies of the admin flag as well as project identity and token headers. Browser code must not set these trusted headers. Local demo and normal editor/judge roles cannot grant stock administration. GET /access reports libraryAdmin after the same trust check so the UI may hide administration tools. The official host must provide the trusted ingress attestation, never a browser-side flag. See the [website integration and role handshake](https://github.com/CurrentTi1024/secure-3d-render-frontend/blob/main/docs/library-admin.md).
- POST /library-admin/assets uploads an approved library asset to this API. Multipart fields are file, name, vendorId, category, revision, requestId. Use existing registered or catalog vendors and built-in or registered categories in the same project. Unclassified is a browse-only fallback; the same GLB, URDF, ZIP and 7z validation and 32 MiB file limit apply. Returns {id,revision}. A completed requestId for the same name/vendor/category/content returns the original result even if the revision changed; reuse with different content or stale revision for a new operation returns code 409.
- Stock uploads are locked. In the configured private MinIO bucket, objects are stored under robotic_workshop/robot_library/{vendor-id}/{category-id}/{asset-uuid}/ with ASCII identifiers and fixed filenames such as model.glb and source.zip. The storage coordinates are immutable; display name or later taxonomy corrections do not rekey objects. Existing user models and prior library material keep their original paths; tenant-scoped catalog lookup and PNG-only browser preview remain unchanged.

## Generation and approval

1. For Image/Video to CAD, send the selected JPEG frame (base64) and normalized positive/negative points to POST /segment. POST /generate uses {kind:"image",name,mask,requestId}; the signed mask token is project-scoped and the provider tracks the associated frame. For Text to CAD use {kind:"text",name,prompt,requestId}. The resulting public {id} is independent of the provider ID. Generate the request ID once per intentional submission and retain it across network retries.
2. GET /tasks?page=1&status=ready or GET /jobs lists current jobs; POST /jobs/{id}/sync drives polling. Queue, status updates, discard and retry do not advance the editable asset revision. POST /jobs/{id}/retry requeues the same public identifier with a new attempt; preserve the original ID on the client.
3. When ready, GET /jobs/{id}/preview/{view} serves six approved orthogonal PNGs (front/back/left/right/top/bottom) produced by one internal render group for newly generated results; legacy /preview defaults to iso. No source file, URL, geometry or browser-side model download is returned.
4. POST /jobs/{id}/decide with {action:"save"|"discard",expectedRevision,requestId} confirms or discards; the save response includes assetId. A saved Text to CAD URDF retains native joints and link metadata for editor adjustment. Provider must deduplicate submit calls by requestId; timeouts can resubmit the same attempt. Real provider availability is a deployment prerequisite.

Task listing supports optional source (image, including video, or text) and query (normalized case-insensitive model-name substring), combined with status before pagination. Empty source/query is unfiltered. Search covers the original requested name and, when the saved asset is still visible, its current name; the latter appears in modelName when different. Counts cover every status under the source and query filters, independent of the selected status or page. activeTotal is the number of pending tasks in the current project before any filters; GET /jobs likewise remains unfiltered for active polling. A saved task may include previewAssetId and previewAssetVersion for its still-visible asset; use these with GET /thumb/{id}?v=… for an authorized PNG. If the asset no longer appears in the project, these fields are omitted. Ready tasks still use the job preview endpoint.

## Unified editor

GET /drafts/{id} returns the selected asset and its Scene snapshot (schemaVersion 1), source metadata and current revision. Start fresh or merge any number of source drafts up to 24 instances, preserving attachment relationships and using fresh instance IDs for clones. An instance pins assetId + assetVersion and optionally has positionMm, rotationDeg, dimensionsMm, joints and parentId/linkId. Joint semantics and limits come from the native model: the wire values in joints and native joint limits use radians for revolute/continuous and metres for prismatic; the UI displays degrees/mm. Asset dimensions and distances use mm. An unlocked native URDF single-model save can store a default joint pose without changing dimensions or source bytes. Subsequent GET drafts and versioned gallery previews use that pose, but existing assemblies keep their saved pose and version. A joint-only save does not mark a model as dimension-calibrated. A library model cannot be resized; native articulated models use uniform dimensional changes to preserve the rig.

POST /drafts/frame uses {revision,frameSeq,scene,...camera fields}; echo frameSeq to let clients discard outdated responses. Send draftId only when viewing a saved assembly whose original referenced version is now hidden, to permit the exact saved instances and their pinned references; it does not authorize fresh uses. Responses contain rendered imagery and measurement/picking data, not model files. POST /drafts/save uses {kind,expectedRevision,requestId,scene,...save fields}; sending an identical request ID and body returns the original result, even on concurrent retries, while reuse with another body returns code 409. For a stale revision, reload and explicitly reconcile; never blindly submit at the new revision.

## Render worker pipeline

See the [Scene technical pipeline](https://github.com/CurrentTi1024/secure-3d-render/blob/main/docs/technical-pipeline.md) for URDF bundle validation, native poses, rendering and data boundaries. A URDF can reference a self-contained static GLB as a visual mesh. The original archive, GLB geometry and embedded materials remain private; browser previews receive rendered PNGs, not robot source or visual mesh files. For the URDF XML grammar, worked relative mesh paths, joint units, and visual/collision scope, see the [URDF and meshes walkthrough](https://github.com/CurrentTi1024/secure-3d-render/blob/main/docs/urdf-worked-example.md).

## Operations

Use PostgreSQL and private TLS MinIO; set MINIO_CA_BUNDLE to an approved PEM trust bundle when using a private CA. The bucket must already exist. Keep API, render worker and AI provider on private routes. Configure ingress request body, concurrency and timeout limits. JSON and stock-admin multipart API routes count actual body bytes even when Content-Length is absent. File upload handlers also validate file size; ingress must enforce an aggregate limit and header/idle timeout for streamed multipart requests, especially on the legacy upload route. Business code 503 can carry Retry-After. PostgreSQL bootstraps the project table once per process, using a short, separate autocommit connection with a database advisory lock; precreate the table when runtime roles must not have DDL privileges. Use synthetic test data, verify image-only response fields in browser integration, and run real storage/renderer/provider and 75-team load gates before production sign-off.

### Loading the standard Robot Library

An authorized operator can run python -m workshop_api.library YYYY/team/project manifest.json
using the internal database, private bucket and renderer configuration. The JSON manifest is an
array of entries with name, category (a built-in or a registered custom category for that project), relative file
(GLB, URDF, ZIP or 7z under the manifest directory), and exact lowercase sha256.
Optional vendor and vendorName must be supplied together; vendor is a 1–64-character
lowercase ASCII identifier (letters, digits and internal hyphens), and unclassified is reserved.
Use an approved vendor display name, not a guess from a model file or its label. Replaying
the same approved name and source digest can update the category and vendor without duplicating
the model or changing its geometry version. Unclassified is a read-only fallback, not an accepted
manifest category; omitting vendor metadata leaves its current value intact.
Approved models are project-scoped, immutable and dimension-locked. Replaying the same
manifest does not create duplicates. Browser uploads can write to the standard library only through the verified first-party stock administrator route /library-admin/assets; ordinary model import does not grant this permission.


### Canonical task detail

GET /jobs/{id} is an editor-only, read-only lookup for a project task ID. The JSON
data is the same flat summary row as /tasks, plus the project revision from the
same snapshot. A missing or different-project task returns business code 404.
A saved task remains in history after its model is soft-deleted, but the deleted
model's preview ID, version and display name are omitted.


### Robot Library facets and references

GET /catalog?scope=library keeps its global vendors list and also returns
vendorFacets matching the selected category and search, independent of vendor
selection and pagination. Both contain id/name pairs.

POST /library-admin/assets accepts optional multipart referenceUrl. To edit
or clear a reference without uploading a new model, POST
/library-admin/assets/{id}/reference with {referenceUrl,expectedRevision};
a null URL clears the link. This returns {id,referenceUrl,revision}. The change
does not rerender or create a model version. Both writes require the trusted
gateway's administrator attestation in the owning project. The API validates
absolute HTTP(S) links and never fetches them; HTTPS is preferred.

GET /catalog and GET /tasks accept pageSize=9 (default), 18, or 36. Counts,
revision, and facets cover the matching set independently of pagination.
