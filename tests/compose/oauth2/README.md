# Local OAuth2 Proxy / OIDC integration proof

This optional fixture uses the **official OAuth2 Proxy v7.14.3 image** and **Dex v2.44.0** (both digest-pinned). It is not a replacement for the company's OAuth2 Proxy image or official identity adapter. It reproduces the browser cookie/authorization/routing boundary with a disposable synthetic identity and independent PostgreSQL/MinIO data. The normal local compose environment remains unchanged.

## Flow

```mermaid
flowchart LR
    Browser["瀏覽器 · OAuth 工作階段"] --> Proxy["OAuth2 Proxy · 路徑分流 / 注入 Authorization"]
    Proxy <-->|"OIDC 登入 / 簽名 ID Token"| Dex["Dex · 本機測試身分"]
    Proxy -->|"A：image/segment，video/*；test-browser"| Image["Image2CAD 測試服務"]
    Proxy -->|"C：公開 API；簽名 Bearer"| Api["Workshop API · PG roster 授權"]
    Proxy -->|"網頁 / 靜態資源"| Web["Web"]
    Api -->|"test-internal"| Render["Render"]
    Workers["Image/Text Worker"] -->|"test-internal"| Image
    Workers -->|"test-internal"| Text["Text2CAD 測試服務"]
    Image & Text -->|"test-internal；私有 callback"| Api
```

- Browser A calls require the public browser key; internal key never appears in browser runtime.
- Browser C calls use the proxy-authenticated session. The official `--set-xauthrequest` option also emits observable ordinary response metadata. Actual Dex returns `X-Auth-Request-Email` and `X-Auth-Request-User` (opaque OIDC subject ID), not NT or Preferred-Username. The fixture maps only the ID header to display metadata; authoritative NT and team membership come from API context. It never exposes authorization or access token response headers. OAuth2 Proxy injects a signed ID token, and the test-only JWT adapter verifies RS256, issuer, audience, expiry and the synthetic identity. PostgreSQL roster owns workspace authorization.
- **Integration finding:** the actual OAuth2 Proxy forwards its session Cookie and Authorization to direct upstream A endpoints. Image segmentation tolerates and ignores these headers. Since the stateless video revision (2026-12-28), video verifies the proxy-injected signed ID token with the same isolated Dex verifier, binds source/result to its owner, and ignores Cookie; no browser-supplied identity is trusted. No credentials are logged or propagated. Private provider paths still reject browser credentials and require the internal key.
- The public gateway's exact route inventory is checked against the frontend canonical registry. Execute, callback, Render and unknown APIs are not exposed. The built-in proxy is not modified.
- The 420-second local upstream timeout accommodates the default 300-second Prompt Check budget; adapt the actual company proxy's timeout if that budget increases. Default fixture binding is loopback-only; explicit opt-in can bind to a specific trusted private LAN NIC. Fixed synthetic passwords, local HTTP, memory-only OIDC storage and development keys must never be used in production or exposed to a public network. Company test environment uses its HTTPS proxy and actual identity provider instead.

## Start (PowerShell)

Run from the API repository root, with Docker and sibling frontend/render checkouts.

Canonical one-command startup:

```powershell
python tests/compose/oauth2/start.py
```

The helper creates an isolated ignored environment if absent, builds images in dependency order, starts the genuine OAuth2 Proxy + Dex stack and imports the two synthetic teams. Use `--frontend-context` and `--render-context` for differently named checkouts on the first run. The following explicit Compose commands are equivalent and useful for troubleshooting.

```powershell
python tests/compose/oauth2/init.py
# Optional: --frontend-context ../custom-frontend --render-context ../custom-render
$compose = @('-f','compose.yaml','-f','tests/compose/oauth2/compose.oauth2.yaml','--env-file','.local/oauth2-fixture.env','-p','workshop-oauth2-proof-20261226')
# Build the normal shared API image first (the OAuth test image derives from it).
docker compose @compose build image-worker
# Build the frontend, render and test-only API image from the same current checkouts.
docker compose @compose build api web render
docker compose @compose up -d --no-build
docker compose @compose exec api python -m workshop_api.roster_sync --file /run/workshop-adapters/roster.json --expect-count 2 --apply
```

Open http://127.0.0.1:52980/ and use one of the synthetic identities below with password **workshop-test-password**. Grant consent if asked. Do not enter an official company account. The frontend is OAuth2 Proxy only, with no browser token entry or manually injected identity bridge.

- local-fixture-member@example.test: single eligible team.
- local-fixture-ineligible@example.test: authenticated, no eligible team.
- local-fixture-multiteam@example.test: two eligible teams (seed via official CLI below).
- local-fixture-admin@example.test: synthetic administrator, solely for global read-only tests.

The private providers, Render, PostgreSQL and MinIO are not published. Dex publishes a loopback-only login URL (52981); only OAuth2 Proxy publishes the test app (52980). Do not reuse the generated environment for other Compose projects.

```powershell
$env:WORKSHOP_E2E_FRONTEND = (Resolve-Path ../secure-3d-render-frontend).Path
node tests/compose/oauth2/acceptance.mjs
# Requires a writable disposable baseline; run separately from other E2E tests.
$env:WORKSHOP_OAUTH2_PROJECT = 'workshop-oauth2-proof-20261226'
node tests/compose/oauth2/readonly.mjs
docker compose @compose exec image-fixture python -m unittest discover -s /compose-fixtures -p test_producer.py -v
docker compose @compose down # preserves disposable data to allow retest
```

The browser test validates the actual login and session cookie, browser requests without a supplied token, proxy-generated bearer, API signature verification, actual seeded workspace mapping, direct A mask request, key mismatch rejection, unauthorized/private route rejection, and access denial after session removal. The producer suite covers valid/invalid keys, multipart string points, generation/retry, and video timeline.

## Optional private-LAN test URL (explicit opt-in)

The default automated gate is loopback-only. For a disposable test environment shared with teammates on your trusted private LAN, choose your actual NIC address (example only: 192.168.1.5), bind specifically to that address, and allocate unused ports/subnet:

```powershell
python tests/compose/oauth2/init.py --name oauth2-lan --host 192.168.1.5 --allow-private-lan --proxy-port 52982 --dex-port 52983 --backend-subnet 172.31.250.0/24
$composeLan = @('-f','compose.yaml','-f','tests/compose/oauth2/compose.oauth2.yaml','--env-file','.local/oauth2-lan.env','-p','workshop-oauth2-lan')
docker compose @composeLan build image-worker
docker compose @composeLan build api web render
docker compose @composeLan up -d --no-build
docker compose @composeLan exec api python -m workshop_api.roster_sync --file /run/workshop-adapters/roster.json --expect-count 2 --apply
```

Equivalent one-command startup: `python tests/compose/oauth2/start.py --name oauth2-lan --host 192.168.1.5 --allow-private-lan --proxy-port 52982 --dex-port 52983 --backend-subnet 172.31.250.0/24`.

Share the browser URL `http://192.168.1.5:52982/` only within that private LAN. The generated ignored Dex config contains the selected host/ports for issuer and callback. For a private DNS hostname, add `--bind-ip 192.168.1.5` explicitly; ensure that hostname resolves to that NIC on client devices. Public IP, wildcard binding and LAN exposure without opt-in are refused. Do not run this fixture on a public network or use official passwords; local HTTP and known synthetic passwords are intentionally not a production security setup. Company deployment uses its existing HTTPS OAuth2 Proxy and official identity provider.

For optional acceptance on this LAN origin:
```powershell
$env:WORKSHOP_OAUTH2_ORIGIN = 'http://192.168.1.5:52982'
node tests/compose/oauth2/acceptance.mjs
```

## Verified evidence (2026-12-26)

Actual Windows Docker builds and Chromium acceptance ran against API application commit `ad3b527` (NT-only official identity and PG roster), frontend final commit `f251bb6` (verified sidebar/team selection, proxy auth, Windows-safe container startup), and the digest-pinned official OAuth2 Proxy/Dex containers above. Ten checks passed:

1. Exact public route registry parity.
2. Anonymous A and C return 401 even with a supplied browser API key.
3. Real Dex login, signed OAuth callback and HttpOnly session.
4. Actual frontend opens with cookie only, no client token prompt/bridge/bearer and no internal key exposure.
5. Proxy replaces deliberately invalid browser bearer with genuine signed ID token; API validates it and resolves the seeded non-admin roster team.
6. Actual Text2CAD describe / confirm / Y flow creates exactly one task without browser Authorization.
7. Actual Image2CAD file upload / positive point / segment works with browser key only; mask rendered in UI.
8. Direct A call accepts test-browser and rejects test-internal.
9. Authenticated browser cannot reach private execute, callback, Render or unknown routes.
10. Removing OAuth cookie revokes browser access.

All eight provider fixture unit tests passed after the direct A cookie fix. Invalid JWT directly against the API returned HTTP/business 401. A second integration defect was caught: CRLF in the frontend container entrypoint prevented Linux startup; fixed in frontend commit `befa70c`, including Dockerfile line-ending normalization. Real rebuild/start/acceptance passed thereafter; all ten checks passed again on final frontend commit f251bb6. The final authenticated sidebar screenshot verifies long synthetic account and team names fit cleanly.

Local non-versioned screenshot evidence: `.local/oauth2-evidence/01-dex-login.png`, `02-workshop-session.png`, `03-text-prompt-confirm.png`, `04-image-mask.png`. Synthetic identities/data only. No real secrets, cookies or tokens stored in the screenshots.

## Final proxy-only eligibility and identity proof

Final application sources: API `3a0231f`, frontend `c76f5d5`. The pinned official containers and actual local Chromium passed **13/13 focused checks** (the ten earlier checks plus standard response metadata, no-team and multi-team coverage):

- Actual ordinary same-origin API response emits standard `X-Auth-Request-Email` and `X-Auth-Request-User`; browser JavaScript reads them. Dex User is an opaque subject ID, not an NT. The UI uses API-verified `actorNt`; token response headers are absent. No browser-supplied Authorization is needed.
- Same browser signs out eligible member then logs in authenticated no-team identity. API context has no workspaces, null active workspace and all permissions false. Seven direct application/demo deep links display only the standalone eligibility page; four scoped C endpoints return business 403.
- Multi-team identity defaults to Alpha by stable official ID even though Zulu was imported first. Header, sidebar, and dropdown active indicator agree, and selecting Zulu updates all three.
- The legacy demo redirect is relative with query preserved. Actual OAuth proxy tests found and fixed an external-origin regression (Nginx previously returned the internal port 8080 instead of external proxy port 52980). The Windows CRLF-sensitive Nginx template generator was also caught during actual Docker build and fixed. Both final container build and browser pass.
- Canonical startup helper successfully brought up the isolated stack using built images and replayed the two synthetic roster teams idempotently via the official CLI.
- Private-LAN origin and binding options validated with Compose configuration generation; actual browser verification in this proof used loopback, not a real company proxy or external LAN client.

Final screenshot evidence in ignored `.local/oauth2-evidence`: 01 Dex login, 02 verified member workbench, 03 prompt confirmation, 04 rendered segmentation mask, 05 no-team standalone eligibility, 06 default team picker, 07 switched team picker. Team picker screenshots wait for entrance animation completion.

## Historical team/global read-only gate (2026-12-26; pre-Admin override)

Actual official OAuth2 Proxy/Dex and Chromium ran with API `008e132`, frontend `a232938`, synthetic PostgreSQL migration 0010 and real Render service. The guarded `readonly.mjs` test passed all phases:

- Signed administrator's implicit foreign-team default is inspect-only; explicitly selecting the same team unlocks normal editing before any freeze.
- Fresh test-authored saved URDF, pending review and retryable failed task were created while writable.
- Team freeze kept other team writable, but disabled the affected member's generation/import/edit/retry/delete/registration actions and redirected seven editing/tutorial deep links. Public C mutations (including valid retry, save, delete, live editor open/frame, surface cut) were denied; capability was disabled.
- Saved model and pending job remained readable: both sets of seven PNGs (14 valid image headers) and both actual browser 7-view galleries loaded. The preview images are clearly labelled synthetic provider fixtures, not claimed as physical model renders.
- Site-wide freeze dominated an otherwise writable team, and an explicitly selected admin's foreign workspace. Administrator library/config/runtime mutations were forbidden; reads remained available. Team-only freeze still allowed shared library administration as designed.
- Both flags restored to writable automatically, with post-restore member, other-team and administrator permissions verified. No real data, credentials, or production databases were modified.

Actual ignored screenshot evidence: `.local/oauth2-evidence/08-readonly-home.png`, `09-readonly-task-preview.png`, `10-readonly-model-preview.png`, `11-global-freeze-member.png`, `12-global-freeze-admin.png`. Do not run flag-mutating tests concurrently with broad writable E2E on the same disposable stack.

## Historical Robot Library maintenance (2026-12-26; pre-Admin override)

Actual signed OAuth2/Dex, Chromium, PostgreSQL, MinIO and Render were exercised against API runtime `129dc06` and frontend `4116102`. The guarded acceptance uses only synthetic local data and a small articulated URDF. Run serially on the prepared disposable fixture (not alongside a writable E2E test):

```powershell
$env:WORKSHOP_OAUTH2_PROJECT = 'workshop-oauth2-proof-20261226'
node tests/compose/oauth2/library-admin.mjs
```

All eight phases passed: real URDF upload/publish with seven Render views; assembly save pinning both source instances; signed administrator metadata edit under team read-only (including keyboard-editable vendor/category and reference URL); catalog filters/facets/editor taxonomy reflecting the new metadata; global read-only suppressing and rejecting shared administrator mutations; signed administrator soft delete under team read-only with idempotent replay; automatic restoration of both test flags; and historical saved assembly opening/rendering from unchanged pinned native URDF bytes after deletion. Forged member writes, stale revision updates, deleted direct detail/preview requests and raw model browser responses were also checked.

The OAuth gateway allows the public Workbench feature prefix `/api/workbench/v1/library/`, including update and delete. Authorization remains server-side on each write. Frontend admin visibility uses one verified selected-workspace context to avoid the focus refresh race found by this real test.

Ignored local evidence: `.local/oauth2-evidence/13-library-edit.png` through `19-library-pinned-assembly.png`. No real customer assets, identities or production infrastructure were touched.

## Final serial cross-service regression

A fresh serial run against the isolated signed OAuth2 fixture passed all four browser gates on the exact tracked heads API `27616fa`, frontend `4116102`, Render `1e6567f`. Running containers were the existing verified application builds: API source `129dc06` plus later test/documentation-only changes, frontend `4116102`, Render `1e6567f`.

| Test | Observed result |
| --- | --- |
| `tests/compose/acceptance.mjs` | 13 phases PASS, 129 observed browser requests, 36.624 seconds, zero JavaScript errors and zero raw-model browser responses. Actual UI image/video/text, six-round prompt interview, seven-view save and physical Render dimensions/joints, mixed assembly reopen, failure/retry, import/delete. |
| `tests/compose/oauth2/acceptance.mjs` | 13 checks PASS including anonymous/private-route denial, signed identity, no-team standalone, stable multi-team selection and actual UI mask/prompt. |
| `tests/compose/oauth2/readonly.mjs` | All five phases PASS including 14 PNG preview headers/UI, direct write denial and team/global flag restoration. |
| `tests/compose/oauth2/library-admin.mjs` | All eight phases PASS including actual signed edit/filter/delete, global freeze, retained source/pins and historical assembly rendering; flags restored writable. |

Synthetic Image2CAD/Text2CAD providers simulate the agreed contract; this is not a test of the company's real AI services or proxy. The local PostgreSQL, MinIO, Render, Chromium and official OAuth2/Dex services are real.

## Inline taxonomy search and creation

Final frontend `04345ff` was rebuilt in Docker, then the actual signed OAuth2 `library-admin.mjs` gate passed all ten phases. Upload and edit each searched existing vendor/category via the real remote query, excluded duplicate Add, created two distinct new entries in place through the real config API, and automatically selected them. The fullwidth vendor lookup sent the canonical keyword; excess whitespace in a new category normalized to the persisted display name. The upload form published the actual seven-view URDF; editing persisted the new classification and filters/editor tree reflected it. Forged member creation and site-frozen administrator creation were rejected. The previous deletion/pin/reopen checks and flag restoration also passed. Actual ignored screenshots: `20-library-upload-taxonomy.png`, `13-library-edit.png`.

## Official references

- [OAuth2 Proxy v7.14 behavior](https://oauth2-proxy.github.io/oauth2-proxy/7.14.x/behaviour/)
- [OAuth2 Proxy configuration](https://oauth2-proxy.github.io/oauth2-proxy/configuration/overview/)
- [Dex local connector](https://dexidp.io/docs/connectors/local/)
- [PyJWT usage](https://pyjwt.readthedocs.io/en/latest/usage.html)

This verifies an isolated real OAuth2 Proxy container and local IdP, not the actual company's proxy configuration, roster source, or production infrastructure. Those still require company-side integration.


### Revised Admin read-only semantics (migration 0011)
The updated browser scripts expect verified Admin to bypass both site and team freeze, retain shared library controls, and still select foreign teams explicitly without delegated registration. Non-admin frozen behavior is unchanged. Actual PG/MinIO/Render focused acceptance passed. The updated scripts were then exercised serially against the rebuilt isolated OAuth2/Dex + PostgreSQL/MinIO/Render stack with API `86f3d28`, migration 0011, and the frontend catalog/tooltip working-copy revision based on `250ab42` (before final frontend commit). Both signed Chromium scripts exited 0; database readback confirmed team=false and global=false after execution.
- `readonly.mjs`: implicitly selected foreign Admin is inspect-only; explicitly selected Admin remains writable in team/global freeze and can update shared config, without delegated registration. Ordinary frozen tools retain normal homepage layout and report accessible blocked reasons via aria-description (no native title); history and seven-view images remain readable, mutating routes/deep links blocked.
- `library-admin.mjs`: real native URDF seven-view generation, upload/taxonomy drag/drop, edit under team freeze, exact pagination/facet counts, immutable assembly pins, optional complete category dropdown, multi-select vendor popup with searchable 13-choice vertical scroll and desktop/mobile no overflow, category change clears vendor selection. Verified actual shared config/update while globally frozen and soft-delete with both freezes set, no raw model browser downloads. Temporary count-matrix models soft deleted.
- Screenshots remain local/ignored under `.local/oauth2-evidence/`: 08–12 read-only, 14 filters, 22/23 counts and reset, 25–27 responsive filters, 16 global Admin, 17/18 deletion, 19 historical pinned assembly. This is synthetic fixture evidence, not company OAuth/PROD validation.

## Dated release gate: actual browser acceptance (Dec 29)

The API workflow now starts a separate freshly created **loopback-only** Compose
project after its real PostgreSQL / MinIO / Render integration suite. It uses
official OAuth2 Proxy and Dex, the pinned frontend and Render image, actual
PostgreSQL, MinIO, API and image/text workers. Only CAD generation and
segmentation providers are synthetic; browser requests are never intercepted.
For this fixture only the multi-image capability is explicitly enabled.

`tests/compose/dec29-browser.mjs` checks multi-image independent mask
confirmation and one callback job; video segment/propagate and playable H.264
mask preview before job submission; ISO-first seven-view review and save;
persistent camera picker and exact raster dimensions; explicit missing
assembly name; FB_ngon GLB resize and mixed assembly reopen; native surface-cut
preview/apply; administrator-only download/delete and unpublished filter;
case-insensitive NT query and DB-maintained resource links. The workflow fails
on any missing assertion and uploads synthetic screenshots and report; it
removes the disposable project and volumes on exit. The seeded provider's
preview PNGs are synthetic; live editor frames and imported asset rendering
use the actual Render service. This is not a test of the company's live AI
providers or identity system. The preceding API release gate separately
exercises all actual storage and renderer contracts and permission boundaries.

Local prerequisites: Docker Compose, Node 24, Google Chrome/Chromium, FFmpeg,
a built disposable MinIO image tagged `workshop-v2-minio:2025-10-15`, and the
pinned sibling checkouts. Set `WORKSHOP_MULTI_IMAGE_ENABLED=1` for this
isolated fixture, start a fresh project using `start.py`, and run the script
with `WORKSHOP_COMPOSE_FIXTURE=1`, `WORKSHOP_E2E_ORIGIN` (HTTP 127.0.0.1),
`WORKSHOP_OAUTH2_PROJECT` (the disposable Compose name),
`WORKSHOP_E2E_FRONTEND`, `WORKSHOP_E2E_VIDEO` (small H.264 MP4 with >=16
frames), `WORKSHOP_CHROMIUM`, and `WORKSHOP_E2E_EVIDENCE` (output directory).
Do not use official identities, credentials, storage, or company infrastructure.

### Actual Dec 29 browser baseline result

GitHub Actions [run 52350169317](https://github.com/CurrentTi1024/secure-3d-render-api/actions/runs/52350169317)
(API `a0d50c8`, frontend `08501b9`, Render `e04e2b1`) passed all
232 actual PG/MinIO/Render release cases without skips, and all 11 browser
phases with 176 same-origin browser requests and zero JavaScript errors.
The [genuine screenshot/report archive](https://github.com/CurrentTi1024/secure-3d-render-api/actions/runs/52350169317/artifacts/18072399398)
covers all three media modes, actual callback/PNG/save/reopen, playable
masked video, live DBA business-limit validation, GLB extension
resize/assembly, native imported cube cut preview/apply, articulated URDF
seven Native Render PNGs and signed administrator/member library boundaries.
It also uncovered and drove a fix to obsolete local-prepare SQL from before
0014. The runner's original screenshots lacked CJK fonts; the subsequent
gate installs Noto CJK and takes full-page screenshots.

The expanded gate additionally tests every camera view, pan/orbit, zoom,
selection raster drag/release, instance move/rotate/scale with history,
two-hit measurement and hover visibility, native shallow ellipse and concave
polygon preview/cancel and rectangle apply, duplicate save rejection and
saving interlock, actual articulated URDF joint preview/save and reopen,
multi-photo carousel/add/drop/card deletion and an ordinary-browser response
audit for raw model MIME, signed MinIO URLs, and internal storage descriptors.
These expanded assertions qualify only when the latest pinned CI actually
passes. A separate mocked-UI test exercises transient 503 save presentation;
the full-stack test checks the actual save-in-progress interlock and real
duplicate-name 409 without intentionally forcing a synthetic 503.
