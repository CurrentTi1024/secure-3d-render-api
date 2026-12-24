# Compatibility and verification fixtures

`receipt-adapter-contract.openapi.json` is an immutable regression fixture for the
existing `receipt_v23` adapter, not an API contract for new development. It preserves
the existing request/recovery validation cases until the deployed protocol has been
drained and retired. The authoritative interface design is in [V2.4](../../docs/v2.4).

`postgresql-constraints.sql` is a rollback-only SQL regression on a disposable,
fully migrated PostgreSQL instance. Never run database test fixtures on production.
