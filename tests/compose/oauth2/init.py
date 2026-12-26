"""Create isolated disposable OAuth fixture environment; never import real credentials."""
import argparse
import base64
import secrets
from pathlib import Path

root = Path(__file__).resolve().parents[3]
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--frontend-context", default="../secure-3d-render-frontend")
parser.add_argument("--render-context", default="../secure-3d-render")
args = parser.parse_args()
target = root / ".local/oauth2-fixture.env"
if target.exists():
    raise SystemExit(f"{target} already exists; reuse its random disposable secrets.")
replacements = {
    "HOST_BIND_IP": "127.0.0.1",
    "WEB_PORT": "52979",
    "WORKSHOP_ORIGIN": "http://127.0.0.1:52980",
    "FRONTEND_CONTEXT": args.frontend_context,
    "RENDER_CONTEXT": args.render_context,
    "WORKSHOP_ADAPTER_DIR": "./tests/compose/oauth2",
    "WORKSHOP_FIXTURE_TOKEN": secrets.token_hex(32),
    "LOCAL_PG_PASSWORD": secrets.token_hex(24),
    "LOCAL_MINIO_ACCESS_KEY": secrets.token_hex(16),
    "LOCAL_MINIO_SECRET_KEY": secrets.token_hex(32),
    "WORKSHOP_BACKEND_SUBNET": "172.31.249.0/24",
}
lines = []
for line in (root / ".env.local.example").read_text().splitlines():
    key, _, _ = line.partition("=")
    lines.append(f"{key}={replacements[key]}" if key in replacements else line)
lines.append("OAUTH2_FIXTURE_COOKIE_SECRET=" + base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())
target.parent.mkdir(parents=True, exist_ok=True)
target.write_text("\n".join(lines) + "\n")
print(f"Created {target}")

