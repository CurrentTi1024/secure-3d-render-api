"""Create a new disposable local Compose environment once, without revealing secrets."""

import argparse
import ipaddress
import os
import secrets
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def prepare(root, host, port, bind="0.0.0.0"):
    address = ipaddress.IPv4Address(host)
    if not any(
        address in ipaddress.IPv4Network(network)
        for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    ):
        raise ValueError(
            "Use an explicit RFC1918 LAN IPv4 address, not loopback or a public IP."
        )
    if bind not in {"0.0.0.0", str(address)}:
        raise ValueError("Bind must be 0.0.0.0 or the advertised LAN IPv4.")
    if not 1024 <= port <= 65535:
        raise ValueError("Use an unprivileged Web port in 1024–65535.")
    target = root / ".env"
    if target.exists() or target.is_symlink():
        raise FileExistsError(
            ".env already exists; no changes made. Edit it deliberately or use another checkout."
        )
    env = (root / ".env.local.example").read_text(encoding="utf-8")
    env = env.replace("HOST_BIND_IP=0.0.0.0", f"HOST_BIND_IP={bind}")
    env = env.replace(
        "WORKSHOP_ORIGIN=http://192.0.2.10:8080", f"WORKSHOP_ORIGIN=http://{address}:{port}"
    )
    env = env.replace("WEB_PORT=8080", f"WEB_PORT={port}")
    env = env.replace("REPLACE_WITH_RANDOM_32_PLUS_CHAR_TOKEN", secrets.token_hex(24))
    env = env.replace("REPLACE_WITH_RANDOM_HEX_PASSWORD", secrets.token_hex(16))
    env = env.replace("REPLACE_WITH_RANDOM_ACCESS_KEY", secrets.token_hex(12))
    env = env.replace("REPLACE_WITH_RANDOM_SECRET_KEY", secrets.token_hex(24))
    env = env.replace("REPLACE_WITH_RANDOM_32_PLUS_CHAR_RENDER_TOKEN", secrets.token_hex(24))
    if "REPLACE_" in env:
        raise RuntimeError("Unexpected unresolved local template value.")
    for name in ("adapters", "certs", "cutover"):
        (root / ".local" / name).mkdir(parents=True, exist_ok=True)
    # O_EXCL prevents races and symlink overwrite. Windows uses the user's inherited ACL.
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
        stream.write(env)
    return f"http://{address}:{port}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True, help="Explicit local RFC1918 IPv4")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument(
        "--bind", default="0.0.0.0", help="Listen on all interfaces or the explicit LAN IP"
    )
    args = parser.parse_args()
    try:
        origin = prepare(ROOT, args.host, args.port, args.bind)
    except (ValueError, FileExistsError) as exc:
        parser.error(str(exc))
    print("Created ignored .env with random disposable credentials (not displayed).")
    print("Run: docker compose up -d --build")
    print("Open:", origin)
    print("For the synthetic test identity, read WORKSHOP_FIXTURE_TOKEN locally from .env.")


if __name__ == "__main__":
    main()
