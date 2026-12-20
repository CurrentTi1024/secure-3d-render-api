# Workshop V2 API contract

Base path: /api. JSON success is {"code":0,"message":"Success","data":...}; a business failure returns HTTP 200 and a nonzero code with English message and null data. Check HTTP status first: a failed authorization is HTTP 401; unknown routes are HTTP 404. Successful image routes return image/png, not JSON. Browser mutations require X-Workshop: 1 and same-origin context. The trusted gateway must strip and replace its project, role and token headers; never expose gateway credentials to the browser.

## Catalog and import

| Request | Contract |
| --- | --- |
| GET /catalog?scope=single&page=1 | Scopes single, assembly, library, all, published; optional query, exclude, category (arm, gripper, part, quadruped, dexterous_hand, tool; unclassified for library only). Results include items, total, page, pageSize (9), revision. For library only, repeated vendor parameters filter by OR, then AND with category and name before pagination. The vendors array lists all visible project vendors as {id,name}, independent of search, category, selection and page. Library models include vendor and vendorName; legacy entries without approved vendor metadata are grouped as unclassified for vendor filtering. Library entries with missing or unknown categories expose category=unclassified without changing stored data. A judge may only read published results. |
| GET /catalog/{id} | Current visible asset metadata including source, version, dimensions, locked and, if available, links and controls. |
| POST /upload | Multipart file, name, current revision, and optional kind (single or assembly). Returns {id,revision} after committing. Omitted kind retains the legacy single-model naming behavior; explicit kind uses SINGLE- or ASSEMBLY-. Accepts one GLB, a self-contained URDF, or a ZIP or 7z containing one expanded URDF and its relative dependencies, up to 32 MiB. Known file suffixes are stripped from the display name. Encrypted, split or nested 7z archives are not supported. An assembly import creates an editable one-instance assembly that pins a private component, preserves URDF joint controls, and does not infer mating constraints. The component is not a standalone catalog item. |
| POST /catalog/{id}/delete | JSON {expectedRevision,requestId}; returns {id,revision}. Removed from user-facing lists/lookup; keeps DB metadata, object bytes and pinned versions in saved assemblies. Standard library entries cannot be deleted. |
| GET /preview/{id}/{view}?v=1; GET /thumb/{id}?v=1 | Private rendered PNGs for single models and saved assemblies; six orthogonal views front/back/left/right/top/bottom plus optional iso. Pass the catalog version in the optional preview v parameter to prevent a stale view set; returns business code 409 if it no longer matches. The thumb v parameter is required. No geometry is returned. Judges can only preview published snapshots. |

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

Use PostgreSQL and private TLS MinIO; set MINIO_CA_BUNDLE to an approved PEM trust bundle when using a private CA. The bucket must already exist. Keep API, render worker and AI provider on private routes. Configure ingress request body, concurrency and timeout limits. Non-upload API routes count actual body bytes even when Content-Length is absent. The upload handler separately validates the file size; ingress must enforce an aggregate limit and header/idle timeout for streamed multipart requests before the parser. Business code 503 can carry Retry-After. PostgreSQL bootstraps the project table once per process, using a short, separate autocommit connection with a database advisory lock; precreate the table when runtime roles must not have DDL privileges. Use synthetic test data, verify image-only response fields in browser integration, and run real storage/renderer/provider and 75-team load gates before production sign-off.

### Loading the standard Robot Library

An authorized operator can run python -m workshop_api.library YYYY/team/project manifest.json
using the internal database, private bucket and renderer configuration. The JSON manifest is an
array of entries with name, category (arm, gripper, part, quadruped, dexterous_hand, or tool), relative file
(GLB, URDF, ZIP or 7z under the manifest directory), and exact lowercase sha256.
Optional vendor and vendorName must be supplied together; vendor is a 1–64-character
lowercase ASCII identifier (letters, digits and internal hyphens), and unclassified is reserved.
Use an approved vendor display name, not a guess from a model file or its label. Replaying
the same approved name and source digest can update the category and vendor without duplicating
the model or changing its geometry version. Unclassified is a read-only fallback, not an accepted
manifest category; omitting vendor metadata leaves its current value intact.
Approved models are project-scoped, immutable and dimension-locked. Replaying the same
manifest does not create duplicates. No browser route can write to the standard library.
