# Robotic 3D Workbench — Workbench backend V2.4

Current production-oriented code and contract; the sole active design is V2.4.
The 2026-12-27 dated feature branch introduces /api/workbench/v1, PostgreSQL schema workbench and local user_roles. See the [current verification](docs/v2.4/Workbench_AP_RBAC_20261227_Verification.md). Earlier main CI is historical, not qualification of this branch. Actual company
SSO, AI providers, ingress/TLS/IAM and target K8s capacity remain external rollout gates.
Do not treat successful local synthetic tests as production qualification.

## Current contracts and architecture

| Domain | Contract | Machine-readable |
| --- | --- | --- |
| Image / Video CAD | [API](docs/v2.4/Image2CAD_API_v2.4.md) | [OpenAPI](docs/v2.4/Image2CAD_API_v2.4.openapi.json) |
| Text CAD and Prompt Check | [API](docs/v2.4/Text2CAD_API_v2.4.md) | [OpenAPI](docs/v2.4/Text2CAD_API_v2.4.openapi.json) |
| Render and Editor | [API](docs/v2.4/Render_Service_API_v2.4.md) | [OpenAPI](docs/v2.4/Render_Service_API_v2.4.openapi.json) |
| Workbench platform | [API](docs/v2.4/Workshop_Platform_API_v2.4.md) | [OpenAPI](docs/v2.4/Workshop_Platform_API_v2.4.openapi.json) |
| GLB surface cut (disabled by default) | [Feature contract](docs/v2.4/surface-cut-feature-contract.md) | [OpenAPI](docs/v2.4/Surface_Cut_API.openapi.json) |

- [Seven-AP architecture, PostgreSQL/MinIO, Job state machine](docs/v2.4/Workshop_V2.4_Architecture_and_PG.md); [architecture diagram](docs/v2.4/workshop-seven-ap-architecture-v2.4.svg) and [PG ERD](docs/v2.4/workshop-pg-v2.4-erd.svg).
- [Execution and acceptance](docs/v2.4/Workshop_V2.4_Execution_Plan.md); [final independent review](docs/v2.4/Workshop_V2.4_Independent_Review.md); [machine evidence](docs/v2.4/Workshop_V2.4_Final_Integrated_Verification_20261224.json).
- [Deployment and legacy reconciliation](deploy/v2.4/README.md), [Image callback rollout](docs/v2.4/Image2CAD_V24_Deployment_Runbook.md), [Text callback and Prompt Check rollout](docs/v2.4/Text2CAD_V24_Deployment_Runbook.md), [operations](docs/v2.4/Operations_and_Observability.md).

## One-command local/company development

From the API checkout (with matching frontend/render checkouts), start the isolated
**official OAuth2 Proxy + Dex** browser acceptance stack:

```powershell
python tests/compose/oauth2/start.py
```

Open the printed browser URL (default http://127.0.0.1:52980/); this helper builds
and starts the services and imports synthetic teams. See the [fixture guide](tests/compose/oauth2/README.md).
No manual token entry or direct Web login exists. For an expressly trusted private
LAN, opt in and use the actual private IP:

```powershell
python tests/compose/oauth2/start.py --name oauth2-lan --host <private-ip> --allow-private-lan --proxy-port 52982 --dex-port 52983 --backend-subnet 172.31.250.0/24
```

Synthetic data and credentials only. Do not expose the fixture or use real company
data; the default is loopback. Base `scripts/init-local-compose.py` + `docker compose up`
is for isolated **backend regression** services, not browser-authenticated operation.

For approved company PG/MinIO and official identity/providers, use `.env.company.example`
and the reviewed [Compose guide](deploy/v2.4/compose.md); existing company OAuth2 Proxy
remains unchanged, no local storage starts. See the [latest local integration evidence](docs/v2.4/Final_Integration_20261226.json);
company SSO, providers and deployment still require actual company acceptance.
## Production commands

Python 3.12; install pinned direct dependencies using `python -m pip install -r requirements.txt`.
Use verified PostgreSQL TLS, private MinIO HTTPS, and the official identity adapter.
The only deployment entry point is `workshop_api.bootstrap`; the historical demo/staged
modules are unmounted and exist solely for regression and legacy data inventory.
The module names were normalized in this cleanup; when upgrading the image, update
the API/worker/preflight/roster commands together in the deployment manifest.

```bash
# Dedicated migration principal, one-time controlled migration.
python -m alembic upgrade head
python -m workshop_api.preflight
python -m workshop_api.roster_sync --file roster.json --expect-count 75  # dry-run
python -m workshop_api.roster_sync --file roster.json --expect-count 75 --apply --operator-nt APPROVED_OPERATOR_NT
# API and independent worker processes/containers, not three extra services.
python -m uvicorn workshop_api.bootstrap:create_app --factory --host 0.0.0.0 --port 8000 --no-proxy-headers
python -m workshop_api.bootstrap --scope image_video
python -m workshop_api.bootstrap --scope text
```

The active schema head is `0013_workbench_team_members` (9 core tables, two auxiliary
tables: surface-cut intents and short-lived PromptCheck conversation receipts); Alembic never executes at runtime startup. Do not edit historical
migration IDs or use a fresh database assumption for real legacy content.
See the current deployment guide for required environment variables and safe
source-protocol switching. Image receipt mode remains a compatibility/recovery
path; new Text submits fail closed unless callback_v24 and the private Prompt
Check origin are configured. Server-only `WORKSHOP_INTERNAL_API_KEY` are injected via Vault-backed Secrets; callbacks also require the verified source selector. No browser credentials or source CIDR authentication for internal services. The render feature is HTTP synchronous and no raw
GLB/URDF model is returned to a browser.

## Verification

```bash
docker build -t workbench-backend:v2.4-local .
python -m pip install '.[test]'
python -m ruff check src tests
python scripts/verify-receipt-compat-contract.py
python scripts/verify-v24-contract.py
python scripts/verify-v24-text-contract.py
python scripts/verify-v24-render-contract.py
python scripts/verify-v24-platform-contract.py
python -m openapi_spec_validator docs/v2.4/Surface_Cut_API.openapi.json
python scripts/verify-v24-release.py
```

The complete release gate requires disposable loopback PostgreSQL, MinIO and
Render; set all six `WORKSHOP_V23_TEST_*` variables listed by its script.
These established test-only environment keys are retained for automation
compatibility. Never point the suite at a real workshop database or bucket;
any error, failure or unexpected skip fails the gate.

## Repository layout

```
src/workshop_api/
  bootstrap.py                 API and Worker composition
  app.py                       POST, auth, response, request boundaries
  preflight.py / roster_sync.py   Controlled cutover/official identity
  generation_service.py / generation_input.py / generation_routes.py
  receipt_worker.py             Existing receipt protocol recovery/compat
  v24_generation_worker.py / v24_callback.py / v24_prompt_check.py
  platform/                    Identity, assets, config, library, editor
  object_store.py              Private atomic S3 and bounded cleanup
  db.py / render_client_v1.py   PG readiness and private synchronous Render
migrations/                   Frozen Alembic revisions
docs/v2.4/                    Single authoritative active design
deploy/v2.4/                  Current deployment example
tests/fixtures/               Test-only historical compatibility inputs
```

Historical design files remain available through Git history, not as competing
designs. See [AGENTS.md](AGENTS.md) for branch and documentation maintenance rules.

### Preserved compatibility and regression code

The current deployment imports the normalized bootstrap and current platform
routes only. The earlier local demo/staged entrypoints (`main.py`, `stage_app.py`)
are explicitly unmounted in that deployment. The Render repository's existing
editor, vendor-model, taxonomy and workshop benchmark helpers still launch the
local demo; staged PG/MinIO fixture tests exercise the historical route/data
handlers. They cannot be removed without replacing that coverage. The isolated
legacy inventory explains old data and assists a controlled cutover, and the
receipt adapter is needed until accepted receipt-mode work is drained. Historical
Alembic migrations remain immutable. An import-reachability check of the runtime,
migration, benchmark entrypoints and tests identified and removed the unused
staging-only Robot Library binding; no unattached alternate production service
or old release workflow remains.
