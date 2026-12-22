# Shared configuration service (staged)

One PostgreSQL table stores allowlisted frontend configuration groups.
The first callers may enable Robot Library vendor and category options only.
Add each future UI group with a value schema and explicit public projection;
unknown groups fail closed. Authentication and upstream website identity binding
remain application-layer requirements; this service does not expose HTTP routes.

- Remote search accepts a group, bounded offset/limit and literal case-insensitive
  substring. Public readers only see active, non-deleted IDs, slugs, names and
  sort order. Administrator review may include inactive and soft-deleted options.
- A group's ASCII slug and UUID never change. Display labels can be localized
  independently; a deleted slug remains reserved. Restore preserves the prior
  active state, requiring an explicit enable for intentionally disabled choices.
- Call `validate_robot_taxonomy` in the same transaction as a new asset
  write/publish; it validates both FK roles and locks their rows until commit.
  Existing assets may resolve historical labels separately without treating them
  as assignable choices. This helper is not yet wired into production writes.

## Staged HTTP API

Mount `create_common_config_router(service, verified_identity)` only in the
app that installs the shared Workshop response and exception envelope. The
adapter must return `VerifiedConfigPrincipal` from trusted official identity
verification; no header, team-role or localhost shortcut is provided.
Reads need a verified identity; listing hidden options and all mutations need
a verified **global** administrator.

All methods are POST under `/api/common-config/v1`: `list`, `create`,
`update`, `delete`, and `restore`. The list request includes `group` and
optionally `query`, `offset`, `limit`, and `include_hidden`; it returns
`items` and a nullable `next_offset`. Search vendor and category separately
by group. Create returns the UUID; update requires the complete editable
metadata, not the key; delete and restore take only group and UUID.
