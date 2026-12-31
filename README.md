# Robotic 3D Workbench — Workbench backend V2.4

Current production-oriented code and contracts; V2.4 is the sole active design.
Company SSO, actual AI providers, ingress/TLS/IAM and target K8s capacity remain external rollout gates.
Successful isolated infrastructure and synthetic-provider tests are not production qualification.

## 文件索引 · Current contracts and architecture

| Interface | Markdown | Offline HTML | OpenAPI |
| --- | --- | --- | --- |
| Image / Video CAD | [API](docs/v2.4/Image2CAD_API_v2.4.md) | [HTML](docs/v2.4/Image2CAD_API_v2.4.html) | [JSON](docs/v2.4/Image2CAD_API_v2.4.openapi.json) |
| Text CAD and Prompt Check | [API](docs/v2.4/Text2CAD_API_v2.4.md) | [HTML](docs/v2.4/Text2CAD_API_v2.4.html) | [JSON](docs/v2.4/Text2CAD_API_v2.4.openapi.json) |
| Render and Editor | [API](docs/v2.4/Render_Service_API_v2.4.md) | [HTML](docs/v2.4/Render_Service_API_v2.4.html) | [JSON](docs/v2.4/Render_Service_API_v2.4.openapi.json) |
| Workbench platform | [API](docs/v2.4/Workshop_Platform_API_v2.4.md) | [HTML](docs/v2.4/Workshop_Platform_API_v2.4.html) | [JSON](docs/v2.4/Workshop_Platform_API_v2.4.openapi.json) |

| Topic | Authoritative repository documents |
| --- | --- |
| Architecture / ERD | [8 AP architecture](docs/v2.4/Workbench_8AP_Architecture.md) · [PG dictionary](docs/v2.4/Workbench_PG_Schema.md) · [ERD PNG](docs/v2.4/Workbench_PG_ERD.png) · [editable Draw.io](docs/v2.4/Workbench_DB_Schema_ERD.drawio) |
| Job lifecycle / limits | [Image provider runbook](docs/v2.4/Image2CAD_V24_Deployment_Runbook.md) · [Text provider runbook](docs/v2.4/Text2CAD_V24_Deployment_Runbook.md) · [operations](docs/v2.4/Operations_and_Observability.md) |
| Deployment / migration | [Deployment](deploy/v2.4/README.md) · [Compose guide](deploy/v2.4/compose.md) · [0014 schema migration](docs/v2.4/Workbench_PG_0014_Migration.md) · [roster import](docs/v2.4/Official_Roster_Import.md) |
| Specialized feature | [GLB surface cut](docs/v2.4/surface-cut-feature-contract.md) |
| Acceptance | [12/29 regression matrix](docs/verification/Workbench_20261229_Acceptance.md) · [12/30 restriction decisions](docs/v2.4/Workbench_Restrictions_Decisions_20261230.md) · [12/31 defect acceptance](docs/v2.4/Workbench_Bugfix_Acceptance_20261231.md) · [configuration authority audit](docs/v2.4/Workbench_Config_Authority_Audit_20261231.md) · [CI gates](.github/workflows/api-v24.yml) · [development rules](AGENTS.md) |

Frontend and rendering implementation live in [Frontend](https://github.com/CurrentTi1024/secure-3d-render-frontend) and [Render](https://github.com/CurrentTi1024/secure-3d-render).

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
When the local profile is enabled, immediately run `docker compose wait local-prepare`
and require exit code zero before testing. If it fails, inspect
`docker compose logs local-prepare`; do not use the partially started stack.
The official OAuth2 fixture makes that dependency mandatory and fails startup
instead. Company mode has neither local storage nor local-prepare.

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

The active head is `0026_library_asset_type` (multi-image enabled as a standard capability, no feature toggle; 0023 consolidates formal job settings into three runtime rows; 0022 combines vendor links into one JSON array; 0021 seeded DBA settings with remarks, Image/Video retry 30/60/90 seconds and Text retry once after 60 seconds; Text generation 1800 seconds; 0018 16-photo count and provenance constraints; 0017 immutable original photo/final prompt source provenance; 0016 DBA-managed media policy; 0015 resource links). The schema has 10 tables and 135 columns; baseline `0014_workbench_schema_v24`. Stop old writers; populated databases require verified external backup and drain before applying Alembic. 0014 removes its temporary staging schema before commit; no legacy backup schema remains. Both AI workers use callback_v24, no receipt-mode runtime. Official team ID is the scope key. PromptCheck and GLB cut previews do not persist drafts. All roles have no model-download UI. The explicit administrator-only ZIP API remains authorized for retained assets; ordinary members cannot access raw geometry. The current Workbench contract supersedes historical internal examples in frozen producer documents.

## Verification

```bash
docker build -t workbench-backend:v2.4-local .
python -m pip install '.[test]'
python -m ruff check src tests
python scripts/verify-v24-contract.py
python scripts/verify-v24-text-contract.py
python scripts/verify-v24-render-contract.py
python scripts/verify-v24-platform-contract.py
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

Historical immutable migrations and archival records support controlled migration, not alternate production runtimes.

- [12/30 限制決議與整改追蹤](docs/v2.4/Workbench_Restrictions_Decisions_20261230.md)：73 項風險收益、實際修改、留存安全邊界及外部協議驗收。

Fab 靜態環境資產與持久互動 GLB： [Workbench 介面](docs/v2.4/Workshop_Platform_API_v2.4.md) ｜ [Render 私網介面](docs/v2.4/Render_Service_API_v2.4.md)（可選 `lod-build`，Admin `library/display-prepare` 補建舊檔）。
