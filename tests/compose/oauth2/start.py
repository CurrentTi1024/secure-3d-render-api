"""One-command disposable official OAuth2 Proxy/Dex browser stack."""
import argparse
import re
import subprocess
import sys
from pathlib import Path

root = Path(__file__).resolve().parents[3]
folder = Path(__file__).parent
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--name", default="oauth2-fixture", help="Environment and project name suffix")
parser.add_argument("--project-name", help="Explicit existing/new isolated Compose project name")
parser.add_argument("--no-build", action="store_true", help="Reuse already-built local images")
for option in ("frontend-context", "render-context", "host", "bind-ip", "backend-subnet"):
    parser.add_argument("--" + option)
parser.add_argument("--proxy-port", type=int)
parser.add_argument("--dex-port", type=int)
parser.add_argument("--allow-private-lan", action="store_true")
args = parser.parse_args()
if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", args.name):
    parser.error("name must be a lowercase simple filename/project stem")
project = args.project_name or ("workshop-" + args.name)
if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,127}", project):
    parser.error("project-name must be a lowercase Compose project name")
env_file = root / ".local" / f"{args.name}.env"
init_options = []
for option in ("frontend-context", "render-context", "host", "bind-ip", "backend-subnet", "proxy-port", "dex-port"):
    value = getattr(args, option.replace("-", "_"))
    if value is not None:
        init_options.extend(["--" + option, str(value)])
if args.allow_private_lan:
    init_options.append("--allow-private-lan")
if not env_file.exists():
    subprocess.run([sys.executable, str(folder / "init.py"), "--name", args.name, *init_options],
                   cwd=root, check=True)
elif init_options:
    parser.error("the environment already exists; omit network/context options or choose a different --name")

compose = ["docker", "compose", "-f", "compose.yaml", "-f", "tests/compose/oauth2/compose.oauth2.yaml",
           "--env-file", str(env_file), "-p", project]
def run(*parts):
    subprocess.run([*compose, *parts], cwd=root, check=True)

run("config", "--quiet")
if not args.no_build:
    # The synthetic JWT adapter image derives from the shared base API image.
    run("build", "image-worker")
    run("build", "api", "web", "render")
run("up", "-d", "--no-build")
run("exec", "-T", "api", "python", "-m", "workshop_api.roster_sync",
    "--file", "/run/workshop-adapters/roster.json", "--expect-count", "2", "--apply", "--operator-nt", "fixture")
origin = next((line.split("=", 1)[1] for line in env_file.read_text().splitlines()
               if line.startswith("WORKSHOP_ORIGIN=")), "http://127.0.0.1:52980")
print("OAuth browser URL:", origin)
print("Synthetic users: local-fixture-member@example.test / local-fixture-ineligible@example.test / local-fixture-multiteam@example.test / local-fixture-admin@example.test")
print("Synthetic password: workshop-test-password (never use official credentials).")

