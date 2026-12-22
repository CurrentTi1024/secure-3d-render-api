# Opt-in Workshop API staging application

`workshop_api.stage_app.create_stage_app` composes PostgreSQL generation reads and writes without
constructing a global ASGI application. The legacy application is unchanged.

Supply a dedicated `AsyncDatabase`, the externally visible canonical origin, and verified reader
and editor dependencies. These dependencies must be implemented by the trusted host adapter;
there is no default demo identity or production identity shortcut. Use a single same-origin
reverse proxy for web and API. The app sends no CORS opt-in. Requests require explicit
`X-Workshop: 1` and `Content-Type: application/json`. An Origin header, if present, must exactly
match the configured browser origin. Fetch metadata, if present, must be same-origin or none.
These checks are CSRF defense, not identity verification. Headless clients still need credentials.

Use `additional_routers` to mount the common-config router with its verified config principal,
the review-decision router with the shared editor scope, and any approved preview router
with the shared reader scope. Each supplied router must be flat, under `/api/`, and POST-only;
duplicate paths are rejected. JSON requests are capped at 64 KiB counted on receipt. This stage
does not implement multipart uploads or external media references. Binary preview routes may
return verified image bytes, and should still accept JSON requests.

Startup checks the expected Alembic revision and fails closed on mismatch; it never applies DDL.
The app owns the injected pool and disposes it on shutdown or failed startup. For stage
checks, use POST `/api/system/v1/ready` with the same request headers and an empty JSON object.
Readiness does not prove MinIO, provider, or website integration. Do not use it to claim
production readiness. Separate deploy-level probes and ingress limits remain necessary.

Tests use a disposable loopback database and synthetic reader/editor dependencies defined only
inside the tests. Runtime code contains no synthetic identity. Do not expose the test harness
or point it at production databases.
