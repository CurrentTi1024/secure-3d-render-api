"""Create disposable OAuth Compose environment; never import real credentials."""
import argparse
import base64
import ipaddress
from pathlib import Path
import re
import secrets

root = Path(__file__).resolve().parents[3]
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--frontend-context", default="../secure-3d-render-frontend")
parser.add_argument("--render-context", default="../secure-3d-render")
parser.add_argument("--host", default="127.0.0.1", help="Browser-visible IPv4 address or private DNS hostname")
parser.add_argument("--bind-ip", help="Explicit loopback or RFC1918 IPv4 host NIC")
parser.add_argument("--allow-private-lan", action="store_true", help="Explicit opt-in for disposable test-only LAN exposure")
parser.add_argument("--proxy-port", type=int, default=52980)
parser.add_argument("--dex-port", type=int, default=52981)
parser.add_argument("--name", default="oauth2-fixture", help="Local env filename stem")
parser.add_argument("--backend-subnet", default="172.31.249.0/24")
args = parser.parse_args()

if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", args.name):
    parser.error("name must be a simple filename stem")
if not 1 <= args.proxy_port <= 65535 or not 1 <= args.dex_port <= 65535 or args.proxy_port == args.dex_port:
    parser.error("choose two different TCP port numbers")
if not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9.-]{0,252}[a-zA-Z0-9])?", args.host):
    parser.error("host must be an IPv4 IP or DNS hostname, no scheme, path or port")

bind = args.bind_ip or args.host
try:
    address = ipaddress.IPv4Address(bind)
except ValueError:
    parser.error("provide --bind-ip with the host NIC IPv4 when using a DNS hostname")
private_nets = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]
is_lan = any(address in network for network in private_nets)
if address.is_loopback:
    if args.host not in {"127.0.0.1", "localhost"}:
        parser.error("loopback binding requires a loopback browser host")
elif not is_lan or not args.allow_private_lan:
    parser.error("only explicit --allow-private-lan and a specific RFC1918 NIC are permitted")
try:
    host_address = ipaddress.IPv4Address(args.host)
except ValueError:
    host_address = None
if host_address is None and "." in args.host and not args.host.lower().endswith((".local", ".lan", ".internal")):
    parser.error("DNS host must use a private local suffix (.local/.lan/.internal) or a single local name")
if host_address is not None and host_address != address:
    parser.error("advertised IPv4 must match the bind IPv4")
if is_lan and args.host == "localhost":
    parser.error("LAN browser host cannot be localhost")

target = root / ".local" / f"{args.name}.env"
if target.exists():
    raise SystemExit(f"{target} already exists; reuse its random disposable secrets or choose another --name.")
origin = f"http://{args.host}:{args.proxy_port}"
issuer = f"http://{args.host}:{args.dex_port}/dex"
replacements = {
    "HOST_BIND_IP": bind,
    "WEB_PORT": "52979",
    "WORKSHOP_ORIGIN": origin,
    "FRONTEND_CONTEXT": args.frontend_context,
    "RENDER_CONTEXT": args.render_context,
    "WORKSHOP_ADAPTER_DIR": "./tests/compose/oauth2",
    "WORKSHOP_FIXTURE_TOKEN": secrets.token_hex(32),
    "LOCAL_PG_PASSWORD": secrets.token_hex(24),
    "LOCAL_MINIO_ACCESS_KEY": secrets.token_hex(16),
    "LOCAL_MINIO_SECRET_KEY": secrets.token_hex(32),
    "WORKSHOP_BACKEND_SUBNET": args.backend_subnet,
}
lines = []
for line in (root / ".env.local.example").read_text().splitlines():
    key, _, _ = line.partition("=")
    lines.append(f"{key}={replacements[key]}" if key in replacements else line)
lines += [
    "OAUTH2_FIXTURE_COOKIE_SECRET=" + base64.urlsafe_b64encode(secrets.token_bytes(32)).decode(),
    "OAUTH2_FIXTURE_BIND_IP=" + bind,
    "OAUTH2_FIXTURE_PROXY_PORT=" + str(args.proxy_port),
    "OAUTH2_FIXTURE_DEX_PORT=" + str(args.dex_port),
    "OAUTH2_FIXTURE_ORIGIN=" + origin,
    "OAUTH2_FIXTURE_ISSUER=" + issuer,
]
target.parent.mkdir(parents=True, exist_ok=True)
if origin != "http://127.0.0.1:52980" or issuer != "http://127.0.0.1:52981/dex":
    dex = target.with_name(f"{args.name}-dex.yaml")
    template = (Path(__file__).parent / "dex.yaml").read_text()
    dex.write_text(template.replace("http://127.0.0.1:52981/dex", issuer)
                   .replace("http://127.0.0.1:52980", origin), encoding="utf-8")
    lines.append("OAUTH2_FIXTURE_DEX_CONFIG=./.local/" + dex.name)
target.write_text("\n".join(lines) + "\n", encoding="utf-8")
print(f"Created {target}; browser origin={origin}")
if is_lan:
    print("Synthetic identities and HTTP cookies: keep this isolated on the intended private LAN only.")

