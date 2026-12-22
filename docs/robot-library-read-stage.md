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
