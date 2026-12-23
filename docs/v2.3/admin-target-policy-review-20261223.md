# Admin explicit target policy correction (independent candidate)

The latest confirmed product policy allows verified official Admin to operate any active target team, including CAD generation, import/save/delete, model editing and global Robot Library administration. Admin must never submit on another team's behalf. Existing same-team personal registration eligibility remains based on actual membership; Workshop exposes only a permission/handoff, not official submission. Canonical route remains `POST /api/v1/{module}/{function}`.

## Authorization and audit

- Browser may only select an active target with one explicit `X-Workspace-Id`; the verified official token is the sole identity/role source. No implicit cross-team fallback, user-selected NT, self-grant or trust in role headers.
- `access/context.permissions.canEdit` = actual active own membership or verified official Admin with explicit active target; `canSubmitRegistration` = actual own-team membership, independent of canEdit. A no-team Admin can still perform existing global administrative tasks but must select a team before team operations. The listed workspace role flags reflect permissions if that workspace is selected.
- Generation and model final transactions recheck exact workspace UUID, official team ID and active roster, and require either verified membership still present or explicit Admin. Delegated mutation also locks an active observed official role record; if a revoke was observed before that commit, deny. The stored observation never elevates a token. Existing slow external/MinIO/render operations reverify official token after I/O before final commit. No external call while holding DB lock.
- Job/asset ownership remains the selected workspace. Existing created_by, requested_by, decided_by and last_mutation_actor record the real Admin NT for delegation. Existing published/locked model immutability and revision/fence invariants remain; Admin does not bypass these business-state guards.
- No new migration, endpoint, credentials, registration submission, or official role management API. Official SSO must itself provide current authoritative role/roster, including revocation, and official registration independently enforce participant identity in the target team. The local observed role cannot provide guarantee if the upstream incorrectly returns stale or out-of-order authority; that remains an official-provider gate.

## Evidence

- Lightweight actual access/context ASGI route + in-memory roster boundary: explicit cross-team edit, no-target/default own, malformed/duplicate selection, header spoof, judge/member/stale-roster rejection, duplicate observation, role revocation, inactive target, post-I/O fresh check, and generation final transaction scope.
- Existing boundary tests and contract validator re-run locally with pinned dependencies. Full PG+MinIO/Render integration requires disposable loopback services. Added real PG generation tests for explicit target, text and image generation, provider receipt, retry/decision and persisted actor/target; extended PG/MinIO model route acceptance for Admin import/open/frame/rename/save/delete, audit/target and no registration. The isolated full release gate subsequently passed; official SSO and portal qualification remain separate requirements.

### Disposable service-backed release gate

- Executed the complete `scripts/verify-v23-release.py` suite against fresh loopback PostgreSQL 16, MinIO and the real CPU Render image `workshop-render:v23-mixed-opt-local` (1 CPU / 2 GiB). **59 passed, zero skipped, 89.52 s**; one pre-existing Starlette test client deprecation warning. All three test containers reported OOMKilled=false and were removed with their disposable volumes. No real company data, official SSO or AI upstream was contacted.
- Added a real MinIO creation regression in which the official token remains valid but loses its Admin claim after I/O, before finalize: response denied, candidate discarded, manifest remains null, creation lease released, retired prefix recorded, no active observed Admin grant. This passed as part of the 59-test full gate.
- Frontend real browser acceptance is a separate coordinated gate, not included in these 59 API tests.
