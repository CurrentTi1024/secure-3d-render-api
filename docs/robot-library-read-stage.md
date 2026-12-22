# Normalized Robot Library read API (staged)

`POST /api/robot-library/v1/list` uses the application's verified principal
adapter and Workshop response envelope. It returns only `published` assets,
even when the reader is a global administrator. Draft/unlisted admin inventory
and write, upload, preview and download interfaces are not part of this route.

- JSON filter: optional `query` (literal substring in name, model number or vendor
  label), `category_id`, up to 32 `vendor_ids` (OR within vendor selection),
  `limit` (1–100), and `after` (UUID from the previous response).
- The response includes `items`, `next_after`, `vendors`, and `categories`.
  Vendor facets follow the selected category; category facets follow selected
  vendors. Both follow text search but do not depend on the page cursor.
  Use a new cursor whenever search or filter changes; clear stale vendor filters
  when category changes. Data and facets use a single PostgreSQL snapshot.
- Published models retain their original taxonomy when a common config entry is
  disabled/deleted; the separate upload-picker excludes such entries.
- No storage keys, hashes, preview object names, or uploader identities are
  returned. External links are optional HTTP(S) references; the server does
  not fetch them. Any later preview endpoint must authorize each model lookup.

### Protected six-view images

Opt in to `create_robot_library_preview_router(db, scoped_store, verified_identity)`.
`POST /api/robot-library/v1/preview` takes `{"assetId":"UUID","view":"front"}`;
views are `front|back|left|right|top|bottom`. Success is `image/png` binary
with private/no-store and nosniff. Failures use the ordinary API envelope.
Only verified readers and provisioned, published models qualify; even a global
administrator cannot use this route to preview drafts or unlisted models.
The server alone derives canonical storage coordinates, reads the digest
manifest and requested view, validates exact bytes and actual PNG format,
then rechecks the database publication snapshot. No model, key, URL or storage
credentials are served. The client can fetch six single views and cancel
requests it no longer needs; it must revoke transient Blob URLs on close.
