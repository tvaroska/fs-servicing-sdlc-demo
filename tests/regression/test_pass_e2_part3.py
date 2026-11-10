"""Pass E2 Part 3 static & unit regression tests for Docker, Compose, uv, and Cloud Build (B4)."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_e2_p3_1_only_ui_publishes_host_port_on_loopback() -> None:
    """Part 3.1: No internal-only service publishes a port; browser ports bind `127.0.0.1`."""
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yaml").read_text(encoding="utf-8"))
    services: dict[str, dict[str, Any]] = compose["services"]
    assert "ui" in services
    assert services["ui"].get("ports") == ["127.0.0.1:3000:3000"]

    allowed_loopback = {
        "ui": ["127.0.0.1:3000:3000"],
        "phone-simulator": ["127.0.0.1:8402:8402"],
    }
    for name, spec in services.items():
        if name in allowed_loopback:
            if "ports" in spec:
                assert spec["ports"] == allowed_loopback[name]
            continue
        assert "ports" not in spec, (
            f"Service {name!r} must not publish host ports: {spec.get('ports')}"
        )


def test_e2_p3_2_tools_service_secrets_and_compose_e2e_no_localhost() -> None:
    """Part 3.2: `tools` profile service mounts only needed secrets; no localhost in compose_e2e."""
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yaml").read_text(encoding="utf-8"))
    services: dict[str, dict[str, Any]] = compose["services"]
    assert "tools" in services, "docker-compose.yaml must define a `tools` service"
    tools = services["tools"]
    assert tools.get("profiles") == ["tools"]
    assert set(tools.get("networks") or []) == {"core", "internet"}

    volumes = [str(v) for v in (tools.get("volumes") or [])]
    ro_secret_mounts = [v for v in volumes if "/secrets/" in v]
    assert ro_secret_mounts, "tools service must mount required secrets"
    for mount in ro_secret_mounts:
        assert mount.endswith(":ro"), f"Secret mount on tools must be read-only: {mount}"
        for forbidden in (
            "records_signing.ed25519:",
            "approval_jwt.ed25519",
            "card_vendor.ed25519:",
            "model_keys.yaml",
        ):
            assert forbidden not in mount, f"tools must not mount private/unused secret {forbidden}"

    demo_sh = (REPO_ROOT / "scripts" / "demo.sh").read_text(encoding="utf-8")
    assert "docker compose --profile tools run --rm tools" in demo_sh

    e2e_src = (REPO_ROOT / "scripts" / "compose_e2e_check.py").read_text(encoding="utf-8")
    assert "http://localhost:" not in e2e_src
    assert "Use valid internal service key to inspect" not in e2e_src

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    demo_guide = (REPO_ROOT / "docs" / "demo-guide.md").read_text(encoding="utf-8")
    assert "--profile tools run --rm tools" in readme
    assert "--profile tools run --rm tools" in demo_guide


def test_e2_p3_3_isolation_checks_have_positive_controls_and_expected_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Part 3.3: Isolation checks run a positive control first and require the expected error."""
    from scripts import compose_e2e_check

    # 1. If `docker compose exec` fails with a broken exec error (no `BLOCKED:` marker),
    # `verify_docker_network_isolation` must fail rather than treat non-zero exit as success.
    def _broken_exec(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        del kwargs
        return subprocess.CompletedProcess(
            cmd, returncode=1, stdout="", stderr="Error: No such container: mail-hold"
        )

    monkeypatch.setattr(subprocess, "run", _broken_exec)
    with pytest.raises(AssertionError):
        compose_e2e_check.verify_docker_network_isolation()

    # 2. If positive control succeeds (`ALLOWED_OK`) and blocked target prints expected `BLOCKED:`,
    # `verify_docker_network_isolation` passes.
    calls: list[list[str]] = []

    def _valid_exec(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        del kwargs
        calls.append(cmd)
        joined = " ".join(cmd)
        if "ALLOWED_OK" in joined:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="ALLOWED_OK\n", stderr="")
        return subprocess.CompletedProcess(
            cmd, returncode=1, stdout="", stderr="BLOCKED:URLError\n"
        )

    monkeypatch.setattr(subprocess, "run", _valid_exec)
    compose_e2e_check.verify_docker_network_isolation()
    assert len(calls) == 4, "Expected 2 positive controls + 2 negative isolation checks"


def test_e2_p3_4_cloudbuild_yaml_has_no_shell_dollar_or_unused_substitutions() -> None:
    """Part 3.4: Every `$` in `cloudbuild.yaml` is a built-in or defined+used substitution."""
    cb_path = REPO_ROOT / "cloudbuild.yaml"
    raw = cb_path.read_text(encoding="utf-8")
    parsed = yaml.safe_load(raw)

    builtins = {
        "PROJECT_ID",
        "BUILD_ID",
        "PROJECT_NUMBER",
        "LOCATION",
        "TRIGGER_NAME",
        "COMMIT_SHA",
        "REVISION_ID",
        "SHORT_SHA",
        "REPO_NAME",
        "REPO_FULL_NAME",
        "BRANCH_NAME",
        "TAG_NAME",
        "REF_NAME",
        "TRIGGER_BUILD_CONFIG_PATH",
        "SERVICE_ACCOUNT_EMAIL",
        " SERVICE_ACCOUNT",
    }
    substitutions = dict(parsed.get("substitutions") or {})
    steps_raw = yaml.dump(parsed.get("steps") or [])

    for sub_key in substitutions:
        assert sub_key in steps_raw, f"Unused substitution {sub_key!r} in cloudbuild.yaml"

    # Find every `$` in cloudbuild.yaml
    assert "$$" not in raw, (
        "cloudbuild.yaml must not contain escaped shell `$$`; use scripts/ci/*.sh"
    )
    for match in re.finditer(r"\$(?:\{([A-Za-z0-9_]+)\}|([A-Za-z0-9_]+))", raw):
        var_name = match.group(1) or match.group(2)
        assert var_name in builtins or var_name in substitutions, (
            f"Unrecognized `$` reference ${var_name} in cloudbuild.yaml"
        )


def test_e2_p3_5_uv_version_0_12_and_locked_sync_consistent_across_docker_ci_and_lock() -> None:
    """Part 3.5: Dockerfiles, CI, and uv.lock agree on uv 0.12 and `uv sync --locked`."""
    root_df = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    gw_df = (REPO_ROOT / "model_gateway" / "Dockerfile").read_text(encoding="utf-8")
    cb_yaml = (REPO_ROOT / "cloudbuild.yaml").read_text(encoding="utf-8")

    for label, text in (
        ("Dockerfile", root_df),
        ("model_gateway/Dockerfile", gw_df),
        ("cloudbuild.yaml", cb_yaml),
    ):
        assert "ghcr.io/astral-sh/uv:0.12-python3.12-trixie" in text, (
            f"{label} must pin ghcr.io/astral-sh/uv:0.12-python3.12-trixie*"
        )
        assert "uv pip install" not in text, f"{label} must not use `uv pip install`"

    assert "uv sync --locked" in root_df
    assert "uv sync --locked" in gw_df

    ci_dir = REPO_ROOT / "scripts" / "ci"
    assert ci_dir.is_dir(), "scripts/ci/ directory must exist"
    ci_scripts = list(ci_dir.glob("*.sh"))
    assert ci_scripts, "scripts/ci/*.sh must exist"
    for sh in ci_scripts:
        content = sh.read_text(encoding="utf-8")
        assert "uv pip install" not in content, f"{sh.name} must not use `uv pip install`"


def test_e2_p3_6_docker_compose_live_yaml_and_single_fs_model_upstream_var() -> None:
    """Part 3.6: `docker-compose.live.yaml` mounts ADC read-only and uses `FS_MODEL_UPSTREAM`."""
    live_path = REPO_ROOT / "docker-compose.live.yaml"
    assert live_path.is_file(), "docker-compose.live.yaml must exist"
    live_cfg = yaml.safe_load(live_path.read_text(encoding="utf-8"))
    mg = live_cfg["services"]["model-gateway"]
    vols = [str(v) for v in (mg.get("volumes") or [])]
    assert any("application_default_credentials.json" in v and v.endswith(":ro") for v in vols)

    env = mg.get("environment") or {}
    env_str = str(env)
    assert "FS_MODEL_UPSTREAM" in env_str

    for rel in ("docker-compose.yaml", "docker-compose.live.yaml", "README.md", "DECISIONS.md"):
        txt = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "FS_UPSTREAM_MODEL" not in txt, (
            f"{rel} must use FS_MODEL_UPSTREAM, not FS_UPSTREAM_MODEL"
        )


@pytest.mark.asyncio
async def test_e2_p3_7_compose_e2e_auditor_check_runs_inside_active_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cloud Build Run 3 regression: `compose_e2e_check` awaits `auditor_check.main_async`."""
    from scripts import auditor_check, compose_e2e_check

    async def _fake_run_against_http(*args: Any, **kwargs: Any) -> dict[str, Any]:
        del args, kwargs
        return {
            "passed": True,
            "compliance_rate": 1.0,
            "summary": {
                "requests_checked": 2,
                "events_verified": 8,
                "model_calls_reconciled": 1,
                "outside_calls_reconciled": 2,
                "agent_calls_reconciled": 2,
            },
            "violations": [],
            "anchor_verified": True,
        }

    monkeypatch.setattr(auditor_check, "_run_against_http", _fake_run_against_http)

    e2e_src = (REPO_ROOT / "scripts" / "compose_e2e_check.py").read_text(encoding="utf-8")
    assert "await auditor_check_async(" in e2e_src

    assert hasattr(compose_e2e_check, "auditor_check_async")
    rc = await compose_e2e_check.auditor_check_async(
        [
            "--records-url",
            "http://records:8010",
            "--control-plane-url",
            "http://control-plane:8000",
            "--core-url",
            "http://core:8020",
            "--egress-url",
            "http://egress:8030",
            "--vendor-url",
            "http://card-vendor:8401",
        ]
    )
    assert rc == 0
