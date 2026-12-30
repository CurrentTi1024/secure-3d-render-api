"""Validate the resolved local and company Compose service graph, without starting services."""

import json
import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CORE = {"web", "api", "image-worker", "text-worker", "render"}
LOCAL = {"postgres", "minio", "local-prepare", "image-fixture", "text-fixture"}
# These old settings seed common_configs once. Never advertise them as
# live runtime API/Worker environment variables.
MIGRATION_ONLY = {
    "WORKSHOP_SURFACE_EDIT", "IMAGE_CAD_GENERATION_TIMEOUT_SECONDS",
    "TEXT_CAD_GENERATION_TIMEOUT_SECONDS", "GENERATION_DELIVERY_TIMEOUT_SECONDS",
    "GENERATION_RECONCILE_GRACE_SECONDS", "WORKSHOP_PROMPT_CHECK_TIMEOUT_SECONDS",
    "IMAGE_CAD_INTERACTIVE_RETRY_BASE_SECONDS", "WORKSHOP_RENDER_FRAME_DEADLINE_SECONDS",
    "WORKSHOP_RENDER_SAVE_DEADLINE_SECONDS",
}


def config(template, overrides=None):
    path = ROOT / template
    # Operator shell overrides must not alter acceptance of the shipped templates.
    names = {
        line.split("=", 1)[0]
        for line in path.read_text(encoding="utf-8").splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    }
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in names and k not in {"COMPOSE_FILE", "COMPOSE_PROJECT_NAME"}
    }
    env.update(overrides or {})
    result = subprocess.run(
        [
            "docker",
            "compose",
            "--project-name",
            "workshop-config-check",
            "--env-file",
            str(path),
            "config",
            "--format",
            "json",
        ],
        cwd=ROOT,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout)


def verify(local):
    cfg = config(".env.local.example" if local else ".env.company.example")
    services = cfg["services"]
    assert set(services) == CORE | (LOCAL if local else set())
    for name, service in services.items():
        assert bool(service.get("ports")) == (name == "web"), name
    web = services["web"]
    assert len(web["ports"]) == 1 and web["ports"][0]["target"] == 8080
    assert web["ports"][0]["host_ip"] == ("0.0.0.0" if local else "192.0.2.10")
    assert web["environment"]["WORKSHOP_API_ORIGIN"] == "http://api:8000"
    api = services["api"]
    assert api["environment"]["WORKSHOP_ORIGIN"] == web["environment"]["WORKSHOP_PUBLIC_ORIGIN"]
    assert api["environment"]["WORKSHOP_RENDER_V24_STRICT"] == "1"
    assert api["environment"]["WORKSHOP_SEVEN_VIEWS"] == "1"
    assert not (set(api["environment"]) & MIGRATION_ONLY)
    assert api["environment"]["WORKSHOP_PG_POOL_SIZE"] == "4"
    assert api["environment"]["WORKSHOP_PG_MAX_OVERFLOW"] == "2"
    assert web["environment"]["WORKSHOP_PROMPT_CHECK_TIMEOUT_SECONDS"] == "300"
    assert not web["environment"]["WORKSHOP_PROMPT_CHECK_GATEWAY_TIMEOUT_SECONDS"]
    assert not web["environment"]["WORKSHOP_PROMPT_CHECK_FRONTEND_TIMEOUT_SECONDS"]
    assert web["environment"]["WORKSHOP_USER_NT_HEADER"] == "X-User-NT"
    assert web["environment"]["WORKSHOP_USER_NAME_HEADER"] == "X-User-Name"
    assert web["environment"]["WORKSHOP_USER_ID_HEADER"] == "X-User-ID"
    assert web["environment"]["WORKSHOP_USER_DEPARTMENT_HEADER"] == "X-User-Department"
    assert api["stop_grace_period"] in {"420s", "7m0s", "7m"}
    assert api["environment"]["RENDER_URL"] == "http://render:8921"
    assert api["environment"]["WORKSHOP_COMPOSE_LOCAL_STORAGE"] == str(int(local))
    assert api["environment"]["WORKSHOP_FIXTURE_MODE"] == str(int(local))
    assert api["depends_on"]["render"]["condition"] == "service_healthy"
    assert "/health/ready" in " ".join(api["healthcheck"]["test"])
    assert "/system/ready" not in " ".join(api["healthcheck"]["test"])
    assert api["depends_on"]["local-prepare"]["required"] is False
    for name, scope in (("image-worker", "image_video"), ("text-worker", "text")):
        worker = services[name]
        assert worker["healthcheck"]["test"] == ["CMD","python","-m","workshop_api.worker_health","--scope",scope,"--probe","ready"]
        assert worker["environment"]["WORKSHOP_PG_POOL_SIZE"] == "2"
        assert worker["environment"]["WORKSHOP_PG_MAX_OVERFLOW"] == "1"
        assert worker["command"] == ["python", "-m", "workshop_api.bootstrap", "--scope", scope]
        assert worker["depends_on"]["api"]["condition"] == "service_healthy"
        assert worker["environment"]["WORKSHOP_INTERNAL_API_KEY"] == api["environment"]["WORKSHOP_INTERNAL_API_KEY"]
        assert not worker["environment"]["WORKSHOP_FIXTURE_TOKEN"]
        assert not (set(worker["environment"]) & MIGRATION_ONLY)
    render = services["render"]
    assert int(render["mem_limit"]) >= 2 * 1024**3 and int(render["memswap_limit"]) == int(
        render["mem_limit"]
    )
    assert render["environment"]["WORKER_MAX_INFLIGHT"] == "1"
    assert render["environment"]["RENDER_REQUIRE_ASSET_INTEGRITY"] == "1"
    assert render["environment"]["GLB_SURFACE_EDIT"] in {"0", "1"}
    assert render["environment"]["WORKSHOP_INTERNAL_API_KEY"] == api["environment"]["WORKSHOP_INTERNAL_API_KEY"]
    assert {k for k in web["environment"] if k.endswith("_API_KEY")} == {"IMAGE_CAD_BROWSER_API_KEY"}
    assert all(services[n]["environment"]["WORKSHOP_ENV"] == ("development" if local else "production") for n in CORE)
    if local:
        seeds = services["local-prepare"]["environment"]
        assert MIGRATION_ONLY <= set(seeds)
        assert seeds["WORKSHOP_PROMPT_CHECK_TIMEOUT_SECONDS"] == "300"
        assert seeds["IMAGE_CAD_GENERATION_TIMEOUT_SECONDS"] == "600"
        assert api["environment"]["DATABASE_URL"].endswith("@postgres:5432/robotic-3d-workbench")
        assert api["environment"]["MINIO_ENDPOINT_URL"] == "http://minio:9000"
        assert (
            services["minio"]["environment"]["MINIO_ROOT_USER"]
            == api["environment"]["MINIO_ACCESS_KEY"]
        )
        assert (
            services["minio"]["environment"]["MINIO_ROOT_PASSWORD"]
            == api["environment"]["MINIO_SECRET_KEY"]
        )
        assert services["minio"]["entrypoint"] == ["/bin/sh", "-ec"]
        assert (
            services["local-prepare"]["depends_on"]["postgres"]["condition"]
            == "service_healthy"
        )
        for name, scope in (("image-fixture", "IMAGE"), ("text-fixture", "TEXT")):
            fixture = services[name]
            assert fixture["environment"]["WORKSHOP_INTERNAL_API_KEY"] == api["environment"]["WORKSHOP_INTERNAL_API_KEY"]
            assert (
                fixture["environment"]["WORKSHOP_CALLBACK_URL"]
                == "http://api-private:8000/api/workbench/v1/internal/job-callback"
            )
            assert "WORKSHOP_FIXTURE_TOKEN" not in fixture["environment"]
        assert services["image-fixture"]["environment"]["IMAGE_CAD_BROWSER_API_KEY"] == web["environment"]["IMAGE_CAD_BROWSER_API_KEY"]
    else:
        assert api["environment"]["MINIO_ENDPOINT_URL"].startswith("https://")
        assert api["environment"]["WORKSHOP_ORIGIN"].startswith("https://")
        assert api["environment"]["PG_CA_FILE"] and api["environment"]["MINIO_CA_BUNDLE"]
        assert not web["environment"]["WORKSHOP_GATEWAY_SHARED_SECRET"]
    print(
        f"{'Local' if local else 'Company'}: {len(services)} services, only Web port, graph and security settings passed."
    )


def verify_pool_overrides():
    scope = {
        "api": ("API", "5", "0"),
        "image-worker": ("IMAGE_WORKER", "1", "1"),
        "text-worker": ("TEXT_WORKER", "3", "2"),
    }
    overrides = {
        f"WORKSHOP_{prefix}_PG_{key}": value
        for prefix, size, overflow in scope.values()
        for key, value in (("POOL_SIZE", size), ("MAX_OVERFLOW", overflow))
    }
    for template in (".env.local.example", ".env.company.example"):
        services = config(template, overrides)["services"]
        for role, (_, size, overflow) in scope.items():
            environment = services[role]["environment"]
            assert environment["WORKSHOP_PG_POOL_SIZE"] == size
            assert environment["WORKSHOP_PG_MAX_OVERFLOW"] == overflow
        for role in ("web", "render"):
            assert "WORKSHOP_PG_POOL_SIZE" not in services[role]["environment"]
    print("Independent API/image/text pool overrides resolved in both Compose profiles.")


def verify_k8s_runtime_policy_boundary():
    # This example is a runtime Deployment, not the one-time migration Job.
    manifest = (ROOT / "deploy/v2.4/deployment.example.yaml").read_text(encoding="utf-8")
    names = set(re.findall(r"\bname:\s*([A-Z][A-Z0-9_]*)\b", manifest))
    assert not (names & MIGRATION_ONLY), names & MIGRATION_ONLY
    print("K8s runtime manifest has no migration-only policy environment entries.")


if __name__ == "__main__":
    verify_k8s_runtime_policy_boundary()
    verify(True)
    verify(False)
    verify_pool_overrides()
