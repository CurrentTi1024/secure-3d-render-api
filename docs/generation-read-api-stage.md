# Staged PostgreSQL job reads

Not mounted by the production application. Inject `generation_read_router(db, verified_identity)`
only after establishing trusted event membership / administrator identity in the host application.
The router must use the host's existing origin validation and `code/message/data` error handlers.
Never construct `VerifiedReader` from browser assertions or use an unconditional admin adapter.

All methods are POST under `/api/generation/v1`. Optional `?teamId=` must refer to a verified
membership in the caller's event, or be explicitly selected by an event administrator. Omit it to
use a verified default membership. No fallback from unauthorized or missing workspaces.

| Function | Body | Success data |
| --- | --- | --- |
| list | Optional `sourceType`, `phase`, `search`, `limit` (default 24, maximum 100), `cursor` | `{items, nextCursor}` |
| status | `{jobId}` | Job |
| summary | `{}` | `{pendingReview, active}` |

List order is `(createdAt DESC,id DESC)`, and the cursor is `{createdAt,id}` of the last returned
row (or null at the end). Reset it when changing filters or team. Search is a literal,
case-insensitive model-name substring. The database workspace predicate is enforced even if
the caller fabricates a cursor. Active phases are queued, AI running, reconciliation and collecting.
Pending review counts published, nondeleted assets only.

Job fields: `id, sourceType, phase, modelName, createdAt, updatedAt, attemptNo, assetId, assetState`.
Model name and asset fields may be null. Only the current attempt can expose an asset, never while
staging or once soft-deleted. No prompt, raw model bytes, MinIO path, or provider IDs are returned.
No upstream calls, previews, review decisions, submissions, or retries are invoked by these reads.
