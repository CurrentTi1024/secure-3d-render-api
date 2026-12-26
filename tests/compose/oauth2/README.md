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
- Browser C calls use the proxy-authenticated session. OAuth2 Proxy injects a signed ID token, and the test-only JWT adapter verifies RS256, issuer, audience, expiry and the synthetic identity. PostgreSQL roster owns workspace authorization.
- **Integration finding:** the actual OAuth2 Proxy forwards its session Cookie and Authorization to direct upstream A endpoints. A must tolerate and ignore these headers, rely exclusively on the browser key for its API credential check, and never log or propagate them. Private provider paths still reject browser credentials and require the internal key.
- The public gateway's exact route inventory is checked against the frontend canonical registry. Execute, callback, Render and unknown APIs are not exposed. The built-in proxy is not modified.
- The 420-second local upstream timeout accommodates the default 300-second Prompt Check budget; adapt the actual company proxy's timeout if that budget increases. This fixture is loopback-only deliberately; fixed synthetic password, local HTTP, memory-only OIDC storage, and development API keys must never be exposed to LAN or production. The standard LAN Compose option is separate. Company test environment uses its HTTPS proxy and actual identity provider instead.

## Start (PowerShell)

Run from the API repository root, with Docker and sibling frontend/render checkouts.

```powershell
python tests/compose/oauth2/init.py
# Optional: --frontend-context ../custom-frontend --render-context ../custom-render
$compose = @('-f','compose.yaml','-f','tests/compose/oauth2/compose.oauth2.yaml','--env-file','.local/oauth2-fixture.env','-p','workshop-oauth2-proof-20261226')
# Build the normal shared API image first (the OAuth test image derives from it).
docker compose @compose build image-worker
# Build the frontend, render and test-only API image from the same current checkouts.
docker compose @compose build api web render
docker compose @compose up -d --no-build
```

Open http://127.0.0.1:52980/ and use **local-fixture-member@example.test** / **workshop-test-password**. Grant consent if asked. Do not enter an official company account. This test must use explicit frontend proxy authentication mode (configured by the overlay), with no browser token entry and no manually injected identity bridge.

The private providers, Render, PostgreSQL and MinIO are not published. Dex publishes a loopback-only login URL (52981); only OAuth2 Proxy publishes the test app (52980). Do not reuse the generated environment for other Compose projects.

```powershell
$env:WORKSHOP_E2E_FRONTEND = (Resolve-Path ../secure-3d-render-frontend).Path
node tests/compose/oauth2/acceptance.mjs
docker compose @compose exec image-fixture python -m unittest discover -s /compose-fixtures -p test_producer.py -v
docker compose @compose down # preserves disposable data to allow retest
```

The browser test validates the actual login and session cookie, browser requests without a supplied token, proxy-generated bearer, API signature verification, actual seeded workspace mapping, direct A mask request, key mismatch rejection, unauthorized/private route rejection, and access denial after session removal. The producer suite covers valid/invalid keys, multipart string points, generation/retry, and video timeline.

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

## Official references

- [OAuth2 Proxy v7.14 behavior](https://oauth2-proxy.github.io/oauth2-proxy/7.14.x/behaviour/)
- [OAuth2 Proxy configuration](https://oauth2-proxy.github.io/oauth2-proxy/configuration/overview/)
- [Dex local connector](https://dexidp.io/docs/connectors/local/)
- [PyJWT usage](https://pyjwt.readthedocs.io/en/latest/usage.html)

This verifies an isolated real OAuth2 Proxy container and local IdP, not the actual company's proxy configuration, roster source, or production infrastructure. Those still require company-side integration.

