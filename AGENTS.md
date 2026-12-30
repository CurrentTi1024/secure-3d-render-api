# Repository instructions

- Treat `docs/v2.4/` and the current runtime as the sole active design. Before changing
  behavior, read the four applicable API/architecture contracts and the acceptance
  plan; update the canonical MD, HTML, OpenAPI, diagrams and tests as applicable.
- Keep just one latest design in the working tree. Consolidate still-relevant unique
  content before removing superseded docs or implementations; older designs remain
  in Git history. Do not keep competing release scripts, workflow definitions, or
  deployment examples.
- Required compatibility (in-flight task recovery, old persisted assets, protocol
  rollout and immutable Alembic revisions) is not dead code. Preserve its tests and
  retirement criteria until proven safe to remove; historical fixtures are test-only,
  not new implementation guidance.
- Favor the smallest production-safe design: retain core guarantees, explicit
  boundaries, failure handling and maintainability without speculative abstractions.
  Validate partial failure, edge cases, idempotency and cross-repository contracts.
- Work on a separate feature/fix/chore branch based on latest remote main; commit,
  push that branch and report exact test evidence. The user's company performs the
  final merge; never push direct to main without their explicit current request.
- Do not apply example infrastructure, touch production data, or claim a real
  external service/gateway test from local synthetic fixtures.

- Risk–benefit constraint gate: before adding or tightening any user-visible restriction, disclose the affected scenario/layer, current and proposed value, configuration location, demonstrated benefit, failure cost, alternative, and rollback/test plan. Obtain Owner confirmation for a new limit that can interrupt valid use. Never silently truncate or add a second narrower validator; preserve necessary authorization, integrity, actual resource and safety boundaries. List every restriction change in the release review (explicitly say none if none). Operational knobs belong in existing DB configuration when the owning service can apply them without restart; keep physical/transport/infrastructure ceilings separate.
