"""Repository hygiene, governance spine, link integrity, and air-gap tests (`ADR-005`)."""

from __future__ import annotations

import ast
import json
import re
import shutil
import struct
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent

EXCLUDED_DIRS = {
    "node_modules",
    ".next",
    "dist",
    "build",
    "out",
    "__pycache__",
    ".git",
    ".pytest_cache",
    ".venv",
    ".mypy_cache",
    ".ruff_cache",
    "coverage",
    ".terraform",
    "logs",
    "secrets",
    "data",
}

TEXT_EXTENSIONS = {
    ".py",
    ".md",
    ".yaml",
    ".yml",
    ".json",
    ".toml",
    ".ts",
    ".tsx",
    ".css",
    ".mjs",
    ".sh",
    ".svg",
    ".example",
    ".env",
}

FORBIDDEN_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "Hardcoded local home directory path",
        re.compile(r"/usr/local/google/" + r"home|\.c\.googlers\.com"),
    ),
    ("File URI scheme", re.compile(r"file:" + r"///")),
    ("Internal Buganizer ID", re.compile(r"\bb" + r"/\d{6,}\b")),
    (
        "Internal shortlink",
        re.compile(r"\bgo" + r"/(?!mod\b|sum\b|work\b|version\b)[a-zA-Z0-9_-]{3,}"),
    ),
    (
        "Internal monorepo path",
        re.compile(r"//depot/" + r"google3|\bgoogle" + r"3\b"),
    ),
    (
        "Cross-workspace local path",
        re.compile(r"~/" + r"customers|~/notes|~/ideas|~/robotics"),
    ),
    (
        "Scrubbed address fragment (street)",
        re.compile(r"\b111\s+Col" + r"(?:onial|nial)\b", re.IGNORECASE),
    ),
    (
        "Scrubbed address fragment (city/zip)",
        re.compile(r"\bPel" + r"(?:ham|ahm)\b|\b108" + r"03\b", re.IGNORECASE),
    ),
]

LEGACY_BRAND_RE = re.compile(r"\bVertex\s+" + r"AI\b|\bGemini\s+" + r"API\b")
MARKDOWN_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")


def _iter_repo_files() -> Iterator[Path]:
    for path in REPO_ROOT.rglob("*"):
        if any(part in EXCLUDED_DIRS for part in path.relative_to(REPO_ROOT).parts):
            continue
        if path.is_file():
            yield path


def test_zero_github_workflows() -> None:
    gh_workflows = REPO_ROOT / (".git" + "hub") / "workflows"
    assert not gh_workflows.exists(), (
        "CI/CD must use cloudbuild.yaml only (zero .github/workflows/)"
    )


def test_required_governance_spine_and_templates() -> None:
    agents_md = REPO_ROOT / "AGENTS.md"
    claude_md = REPO_ROOT / "CLAUDE.md"
    critical_md = REPO_ROOT / "CRITICAL.md"
    decisions_md = REPO_ROOT / "DECISIONS.md"

    required_files = (
        agents_md,
        critical_md,
        decisions_md,
        REPO_ROOT / "LICENSE",
        REPO_ROOT / "cloudbuild.yaml",
        REPO_ROOT / ".stitch" / "DESIGN.md",
        REPO_ROOT / ".env.example",
        REPO_ROOT / "ui" / ".env.local.example",
        REPO_ROOT / "ui" / "src" / "app" / "icon.svg",
        REPO_ROOT / "docs" / "roadmap.md",
    )
    for req in required_files:
        assert req.is_file(), f"Missing required file: {req.relative_to(REPO_ROOT)}"

    assert agents_md.stat().st_size < 24_000, "AGENTS.md must stay below 24 KB"
    assert critical_md.stat().st_size <= 5_000, "CRITICAL.md must stay <= 5 KB"
    assert decisions_md.stat().st_size <= 25_000, "DECISIONS.md must stay <= 25 KB"
    assert claude_md.is_symlink(), "CLAUDE.md must be a symlink to AGENTS.md"
    assert claude_md.readlink().as_posix() == "AGENTS.md"


def test_no_tracked_secret_env_files() -> None:
    gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert ".env" in gitignore
    assert "!.env.example" in gitignore
    assert "!ui/.env.local.example" in gitignore

    if (REPO_ROOT / ".git").exists():
        proc = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "ls-files"],
            check=True,
            capture_output=True,
            text=True,
        )
        tracked = set(proc.stdout.splitlines())
        forbidden_env = {
            p
            for p in tracked
            if (p == ".env" or p.startswith(".env.") or p.startswith("ui/.env"))
            and p not in {".env.example", "ui/.env.local.example"}
        }
        assert not forbidden_env, f"Secret env files must not be tracked: {forbidden_env}"


def test_zero_forbidden_leaks_in_text_files() -> None:
    self_path = Path(__file__).resolve()
    violations: list[str] = []

    for path in _iter_repo_files():
        if path.resolve() == self_path:
            continue
        if path.suffix.lower() not in TEXT_EXTENSIONS and path.name not in {
            "Dockerfile",
            "LICENSE",
            ".gitignore",
            ".dockerignore",
        }:
            continue
        content = path.read_text(encoding="utf-8", errors="ignore")
        rel = path.relative_to(REPO_ROOT).as_posix()
        for label, pattern in FORBIDDEN_PATTERNS:
            match = pattern.search(content)
            if match:
                violations.append(f"{rel}: {label} ({match.group(0)!r})")
        if path.suffix.lower() == ".md":
            brand_match = LEGACY_BRAND_RE.search(content)
            if brand_match:
                violations.append(
                    f"{rel}: Legacy branding ({brand_match.group(0)!r}) — use 'Gemini platform'"
                )

    assert not violations, "Hygiene violations found:\n" + "\n".join(violations)


def test_markdown_relative_links_resolve() -> None:
    broken: list[str] = []
    for md_path in _iter_repo_files():
        if md_path.suffix.lower() != ".md":
            continue
        text = md_path.read_text(encoding="utf-8")
        # Strip fenced code blocks before scanning links
        stripped = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
        for raw_target in MARKDOWN_LINK_RE.findall(stripped):
            target = raw_target.strip().split()[0]
            if target.startswith(("http://", "https://", "mailto:", "#")):
                continue
            file_part = target.split("#", 1)[0]
            if not file_part:
                continue
            resolved = (md_path.parent / file_part).resolve()
            if not resolved.exists():
                broken.append(f"{md_path.relative_to(REPO_ROOT).as_posix()} -> {raw_target}")

    assert not broken, "Broken relative Markdown links:\n" + "\n".join(broken)


def test_demo_screenshots_exist_and_have_valid_dimensions() -> None:
    images_dir = REPO_ROOT / "docs" / "images"
    expected_pngs = [
        "01-sign-in.png",
        "02-services-catalog-forms.png",
        "03-uc1-card-freeze-chat.png",
        "04-uc2-open-savings-disclosure.png",
        "05-phone-simulator-otp.png",
        "06-uc3-moving-otp-and-notices.png",
        "07-priya-queue-callback-gate.png",
        "08-catalog-broad-scope-review.png",
        "09-auditor-scorecard.png",
        "10-request-audit-timeline.png",
    ]
    pngs = sorted(p.name for p in images_dir.glob("*.png"))
    assert pngs == expected_pngs, f"Expected Pass F scripted PNGs {expected_pngs}, found {pngs}"
    for png_name in expected_pngs:
        png = images_dir / png_name
        raw = png.read_bytes()
        assert raw[:8] == b"\x89PNG\r\n\x1a\n", f"Invalid PNG header: {png.name}"
        width, height = struct.unpack(">II", raw[16:24])
        assert (width, height) == (1280, 800), f"{png.name} must be 1280x800, got {width}x{height}"
        assert b"Pel" + b"ham" not in raw, f"Metadata leak in {png.name}"
        assert b"Col" + b"onial" not in raw, f"Metadata leak in {png.name}"

    gif = images_dir / "demo.gif"
    assert gif.is_file(), "Missing animated docs/images/demo.gif"
    gif_raw = gif.read_bytes()
    assert gif_raw[:6] in {b"GIF89a", b"GIF87a"}, "Invalid GIF header in demo.gif"
    gif_w, gif_h = struct.unpack("<HH", gif_raw[6:10])
    assert (gif_w, gif_h) == (1280, 800), f"demo.gif must be 1280x800, got {gif_w}x{gif_h}"


def test_no_legacy_agents_package_or_imports() -> None:
    assert not (REPO_ROOT / "agents").exists(), "Legacy agents/ directory must be removed"
    legacy_import_re = re.compile(r"^\s*(?:from\s+agents\b|import\s+agents\b)", re.MULTILINE)
    offenders: list[str] = []
    for path in _iter_repo_files():
        if path.suffix != ".py":
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if legacy_import_re.search(text):
            offenders.append(path.relative_to(REPO_ROOT).as_posix())
    assert not offenders, f"Legacy agents.* imports found in: {offenders}"


def test_compose_networks_v1_and_ui_bff_hygiene() -> None:
    compose_data = yaml.safe_load((REPO_ROOT / "docker-compose.yaml").read_text(encoding="utf-8"))
    networks = compose_data.get("networks", {})
    expected_internal = {
        "internet": False,
        "front": True,
        "core": True,
        "sp_address": True,
        "sp_mailhold": True,
        "sp_open": True,
        "sp_close": True,
    }
    for net_name, is_internal in expected_internal.items():
        assert net_name in networks, f"Missing network {net_name} in docker-compose.yaml"
        assert bool(networks[net_name].get("internal", False)) is is_internal

    services = compose_data.get("services", {})
    expected_service_nets = {
        "ui": {"internet", "front"},
        "channel": {"front", "core"},
        "orchestrator": {"core", "sp_address", "sp_mailhold", "sp_open", "sp_close"},
        "control-plane": {"core"},
        "records": {"core", "sp_address", "sp_mailhold", "sp_open", "sp_close"},
        "anchor-writer": {"core"},
        "core": {"core", "sp_address", "sp_mailhold", "sp_open", "sp_close"},
        "model-gateway": {"internet", "core", "sp_address"},
        "egress": {"internet", "core", "sp_address"},
        "address-change": {"sp_address"},
        "mail-hold": {"sp_mailhold"},
        "open-account": {"sp_open"},
        "close-account": {"sp_close"},
        "card-vendor": {"internet"},
        "phone-simulator": {"internet"},
        "tools": {"core", "internet"},
    }
    for svc_name, expected_nets in expected_service_nets.items():
        assert svc_name in services, f"Missing service {svc_name} in docker-compose.yaml"
        actual_nets = set(services[svc_name].get("networks", []))
        assert actual_nets == expected_nets, (
            f"Service {svc_name} networks {actual_nets} != {expected_nets}"
        )
        cmd = str(services[svc_name].get("command", ""))
        assert "agents." not in cmd, f"Legacy agents.* command in {svc_name}: {cmd}"

    run_all_text = (REPO_ROOT / "scripts" / "run_all.sh").read_text(encoding="utf-8")
    assert "agents." not in run_all_text
    assert "bank.records.server" in run_all_text
    assert "bank.control_plane.server" in run_all_text
    assert "bank.core.server" in run_all_text
    assert "bank.orchestrator.server" in run_all_text
    assert "bank.channel.server" in run_all_text

    pkg = json.loads((REPO_ROOT / "ui" / "package.json").read_text(encoding="utf-8"))
    deps = pkg.get("dependencies", {})
    assert "jose" in deps and "bcryptjs" in deps
    assert (REPO_ROOT / "ui" / "src" / "app" / "api" / "session" / "route.ts").is_file()
    assert (
        REPO_ROOT / "ui" / "src" / "app" / "api" / "channel" / "[...path]" / "route.ts"
    ).is_file()
    assert (REPO_ROOT / "ui" / "src" / "app" / "api" / "staff" / "[...path]" / "route.ts").is_file()
    queue_page = (REPO_ROOT / "ui" / "src" / "app" / "staff" / "queue" / "page.tsx").read_text(
        encoding="utf-8"
    )
    assert "Log the call-back first." in queue_page


def test_compose_secret_mounts_least_privilege() -> None:
    """Verify every compose service mounts only its own keys (Fix 2)."""
    compose_data = yaml.safe_load((REPO_ROOT / "docker-compose.yaml").read_text(encoding="utf-8"))
    services = compose_data.get("services", {})
    assert services, "docker-compose.yaml must define services"

    private_key_owners = {
        "web_identity.ed25519": "ui",
        "control_plane_approval.ed25519": "control-plane",
        "records_signing.ed25519": "records",
        "card_vendor.ed25519": "card-vendor",
        "deployer.ed25519": "tools",
        "anchor_writer.ed25519": "anchor-writer",
    }

    specialist_bundle_map = {
        "address-change": "address_change.yaml",
        "mail-hold": "mail_hold.yaml",
        "close-account": "close_account.yaml",
        "open-account": "open_account.yaml",
    }

    for svc_name, svc_cfg in services.items():
        volumes = [str(v) for v in svc_cfg.get("volumes", [])]
        for vol in volumes:
            host_src = vol.split(":", 1)[0].rstrip("/")
            assert host_src != "./secrets", (
                f"Service {svc_name!r} mounts the whole ./secrets directory: {vol}"
            )
            src_name = Path(host_src).name
            # Check private key mounts (.ed25519 but not .ed25519.pub)
            if src_name.endswith(".ed25519"):
                expected_owner = private_key_owners.get(src_name)
                assert svc_name == expected_owner, (
                    f"Private key {src_name!r} mounted in {svc_name!r}; "
                    f"only {expected_owner!r} may mount it"
                )

        if svc_name in specialist_bundle_map:
            expected_bundle = f"./secrets/services/{specialist_bundle_map[svc_name]}"
            host_sources = {v.split(":", 1)[0] for v in volumes}
            assert expected_bundle in host_sources, (
                f"Specialist {svc_name!r} must mount {expected_bundle}"
            )
            for src in host_sources:
                if src.startswith("./secrets/"):
                    assert src.endswith(".ed25519.pub") or src == expected_bundle, (
                        f"Specialist {svc_name!r} has non-least-privilege secret mount: {src}"
                    )


def test_litellm_local_model_cost_map_offline_hygiene() -> None:
    """Ensure client-side LiteLLM never fetches remote cost maps inside offline networks."""
    common_env = (REPO_ROOT / "docker" / "common.env").read_text(encoding="utf-8")
    assert "LITELLM_LOCAL_MODEL_COST_MAP=True" in common_env

    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "LITELLM_LOCAL_MODEL_COST_MAP=True" in env_example

    run_all = (REPO_ROOT / "scripts" / "run_all.sh").read_text(encoding="utf-8")
    assert "LITELLM_LOCAL_MODEL_COST_MAP" in run_all

    screenshots_py = (REPO_ROOT / "scripts" / "capture_screenshots.py").read_text(encoding="utf-8")
    assert '"LITELLM_LOCAL_MODEL_COST_MAP": "True"' in screenshots_py


def test_only_ui_publishes_host_port_on_loopback() -> None:
    """No internal-only service publishes a port; browser ports bind `127.0.0.1`."""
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
        assert "ports" not in spec, f"Service {name!r} must not publish host ports"


def test_tools_service_secrets_and_compose_e2e_no_localhost() -> None:
    """`tools` profile service mounts only needed secrets; no localhost in `compose_e2e_check`."""
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yaml").read_text(encoding="utf-8"))
    services: dict[str, dict[str, Any]] = compose["services"]
    assert "tools" in services
    tools = services["tools"]
    assert tools.get("profiles") == ["tools"]
    assert "scripts.auditor_check" in str(tools.get("command") or "")
    assert set(tools.get("networks") or []) == {"core", "internet"}

    expected_sqlite = {
        "records": "FS_RECORDS_DB_URL",
        "control-plane": "FS_CONTROL_PLANE_DB_URL",
        "core": "FS_CORE_DB_URL",
        "channel": "FS_CHANNEL_DB_URL",
    }
    db_host_mounts: set[str] = set()
    for svc_key, env_var in expected_sqlite.items():
        env_str = " ".join(str(x) for x in (services[svc_key].get("environment") or []))
        assert f"{env_var}=sqlite+aiosqlite://" in env_str
        svc_vols = [str(v) for v in (services[svc_key].get("volumes") or [])]
        db_mounts = [v.split(":", 1)[0] for v in svc_vols if v.endswith(":/app/data/db")]
        assert len(db_mounts) == 1
        db_host_mounts.add(db_mounts[0])
    assert len(db_host_mounts) == 4, "Each stateful service must isolate its own SQLite directory"

    volumes = [str(v) for v in (tools.get("volumes") or [])]
    ro_secret_mounts = [v for v in volumes if "/secrets/" in v]
    assert ro_secret_mounts
    for mount in ro_secret_mounts:
        assert mount.endswith(":ro"), f"Secret mount on tools must be read-only: {mount}"
        for forbidden in (
            "records_signing.ed25519:",
            "approval_jwt.ed25519",
            "card_vendor.ed25519:",
            "model_keys.yaml",
        ):
            assert forbidden not in mount, f"tools must not mount {forbidden}"

    demo_sh = (REPO_ROOT / "scripts" / "demo.sh").read_text(encoding="utf-8")
    assert "docker compose --profile tools run --rm tools" in demo_sh

    e2e_src = (REPO_ROOT / "scripts" / "compose_e2e_check.py").read_text(encoding="utf-8")
    assert "http://localhost:" not in e2e_src
    assert "Use valid internal service key to inspect" not in e2e_src

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    demo_guide = (REPO_ROOT / "docs" / "demo-guide.md").read_text(encoding="utf-8")
    assert "--profile tools run --rm tools" in readme
    assert "--profile tools run --rm tools" in demo_guide


def test_isolation_checks_have_positive_controls_and_expected_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Isolation checks run a positive control first and require the expected `BLOCKED:` marker."""
    from scripts import compose_e2e_check

    def _broken_exec(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        del kwargs
        return subprocess.CompletedProcess(
            cmd, returncode=1, stdout="", stderr="Error: No such container: mail-hold"
        )

    monkeypatch.setattr(subprocess, "run", _broken_exec)
    with pytest.raises(AssertionError):
        compose_e2e_check.verify_docker_network_isolation()

    calls: list[list[str]] = []

    def _valid_exec(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        del kwargs
        calls.append(cmd)
        if "ALLOWED_OK" in " ".join(cmd):
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="ALLOWED_OK\n", stderr="")
        return subprocess.CompletedProcess(
            cmd, returncode=1, stdout="", stderr="BLOCKED:URLError\n"
        )

    monkeypatch.setattr(subprocess, "run", _valid_exec)
    compose_e2e_check.verify_docker_network_isolation()
    assert len(calls) == 4


def test_cloudbuild_yaml_has_no_shell_dollar_or_unused_substitutions() -> None:
    """Every `$` in `cloudbuild.yaml` is a built-in or defined+used substitution."""
    raw = (REPO_ROOT / "cloudbuild.yaml").read_text(encoding="utf-8")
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
        "SERVICE_ACCOUNT",
    }
    substitutions = dict(parsed.get("substitutions") or {})
    steps_raw = yaml.dump(parsed.get("steps") or [])
    for sub_key in substitutions:
        assert sub_key in steps_raw, f"Unused substitution {sub_key!r} in cloudbuild.yaml"
    assert "$$" not in raw, "cloudbuild.yaml must not contain escaped shell `$$`"
    for match in re.finditer(r"\$(?:\{([A-Za-z0-9_]+)\}|([A-Za-z0-9_]+))", raw):
        var_name = match.group(1) or match.group(2)
        assert var_name in builtins or var_name in substitutions, f"Unrecognized ${var_name}"


def test_uv_version_0_12_and_locked_sync_consistent_across_docker_ci_and_lock() -> None:
    """Dockerfiles, CI, and uv.lock agree on uv 0.12 and `uv sync --locked`."""
    root_df = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    gw_df = (REPO_ROOT / "model_gateway" / "Dockerfile").read_text(encoding="utf-8")
    cb_yaml = (REPO_ROOT / "cloudbuild.yaml").read_text(encoding="utf-8")

    for label, text in (
        ("Dockerfile", root_df),
        ("model_gateway/Dockerfile", gw_df),
        ("cloudbuild.yaml", cb_yaml),
    ):
        assert "ghcr.io/astral-sh/uv:0.12-python3.12-trixie" in text, f"{label} uv image mismatch"
        assert "uv pip install" not in text, f"{label} must not use `uv pip install`"

    assert "uv sync --locked" in root_df
    assert "uv sync --locked" in gw_df

    ci_scripts = list((REPO_ROOT / "scripts" / "ci").glob("*.sh"))
    assert ci_scripts
    for sh in ci_scripts:
        assert "uv pip install" not in sh.read_text(encoding="utf-8")


def test_docker_compose_live_yaml_and_single_fs_model_upstream_var() -> None:
    """`docker-compose.live.yaml` mounts ADC read-only and uses `FS_MODEL_UPSTREAM`."""
    live_cfg = yaml.safe_load((REPO_ROOT / "docker-compose.live.yaml").read_text(encoding="utf-8"))
    mg = live_cfg["services"]["model-gateway"]
    vols = [str(v) for v in (mg.get("volumes") or [])]
    assert any("application_default_credentials.json" in v and v.endswith(":ro") for v in vols)
    assert "FS_MODEL_UPSTREAM" in str(mg.get("environment") or {})

    for rel in ("docker-compose.yaml", "docker-compose.live.yaml", "README.md", "DECISIONS.md"):
        assert "FS_UPSTREAM_MODEL" not in (REPO_ROOT / rel).read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_compose_e2e_auditor_check_runs_inside_active_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`compose_e2e_check` awaits `auditor_check_async` directly inside the active event loop."""
    from scripts import auditor_check, compose_e2e_check

    async def _fake_run_against_http(*args: Any, **kwargs: Any) -> dict[str, Any]:
        del args, kwargs
        return {
            "passed": True,
            "compliance_rate": 1.0,
            "summary": {"requests_checked": 2, "events_verified": 8},
            "violations": [],
            "anchor_verified": True,
        }

    monkeypatch.setattr(auditor_check, "_run_against_http", _fake_run_against_http)
    e2e_src = (REPO_ROOT / "scripts" / "compose_e2e_check.py").read_text(encoding="utf-8")
    assert "await auditor_check_async(" in e2e_src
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
        ]
    )
    assert rc == 0


def test_falsifiable_rollback_p10_and_subprocess_tests() -> None:
    """Rollback test uses `customer_id`, `P10` uses async barrier, subprocess avoids `PIPE`."""
    tok_src = (REPO_ROOT / "tests" / "security" / "test_tokens_and_core.py").read_text(
        encoding="utf-8"
    )
    assert '"id": "CUST_DIRTY"' not in tok_src
    assert '"customer_id": "CUST_DIRTY"' in tok_src

    defects_src = (REPO_ROOT / "tests" / "regression" / "test_review_defects.py").read_text(
        encoding="utf-8"
    )
    p10_slice = defects_src.split("def test_p10_")[1].split("def test_c1_")[0]
    assert "perf_counter" not in p10_slice
    assert "rglob" not in p10_slice

    mg_src = (REPO_ROOT / "tests" / "security" / "test_model_gateway_proxy.py").read_text(
        encoding="utf-8"
    ) + (REPO_ROOT / "tests" / "conftest.py").read_text(encoding="utf-8")
    assert "stdout=subprocess.PIPE" not in mg_src
    assert "proc.kill()" in mg_src


def test_declarative_ast_rules_and_positive_controls(tmp_path: Path) -> None:
    rules_path = REPO_ROOT / "specs" / "ast.rules.yaml"
    assert rules_path.is_file(), "Missing specs/ast.rules.yaml declarative AST contract"
    raw = rules_path.read_text(encoding="utf-8")
    blocks = [
        c for c in re.split(r"(?m)^---\s*$", raw) if re.search(r"(?m)^id:\s*\S+", c)
    ]
    assert len(blocks) >= 6, "Expected >= 6 rules in specs/ast.rules.yaml"

    ast_grep = shutil.which("ast-grep") or str(
        Path.home() / ".local" / "bin" / "ast-grep"
    )
    if not Path(ast_grep).is_file():
        pytest.skip("ast-grep binary not installed on this runner")

    live = subprocess.run(
        [ast_grep, "scan", "--rule", str(rules_path)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert live.returncode == 0, f"AST scan failed:\n{live.stdout}\n{live.stderr}"

    for idx, chunk in enumerate(blocks):
        id_m = re.search(r"(?m)^id:\s*(\S+)", chunk)
        sev_m = re.search(r"(?m)^severity:\s*(\S+)", chunk)
        path_m = re.search(
            r'(?m)^\s+test_path:\s*["\']?([^"\'\r\n]+)["\']?\s*$', chunk
        )
        assert id_m is not None and sev_m is not None and path_m is not None
        rule_id = id_m.group(1)
        assert sev_m.group(1) == "error", f"{rule_id} must set severity: error"

        case_dir = tmp_path / f"case_{idx}_{rule_id}"
        target_file = case_dir / path_m.group(1)
        target_file.parent.mkdir(parents=True, exist_ok=True)
        single_rule = case_dir / "_rule.yaml"
        single_rule.write_text(chunk.strip() + "\n", encoding="utf-8")

        for key, expected_rc in (("invalid_examples", 1), ("valid_examples", 0)):
            m = re.search(rf"(?m)^\s+{key}:\s*\n((?:\s+-\s+[^\r\n]+\n?)+)", chunk)
            assert m is not None, f"{rule_id} missing metadata.{key}"
            for line in m.group(1).splitlines():
                stripped = line.strip()
                if stripped.startswith("- "):
                    snippet = str(ast.literal_eval(stripped[2:].strip()))
                    target_file.write_text(f"{snippet}\n", encoding="utf-8")
                    res = subprocess.run(
                        [ast_grep, "scan", "--rule", str(single_rule), "."],
                        cwd=case_dir,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    assert res.returncode == expected_rc, (
                        f"{rule_id} ({key}) failed on {snippet!r}:\n{res.stdout}"
                    )


def _extract_fs_env_vars_from_source(source: str) -> set[str]:
    """Return every `FS_*` env var read via `os.getenv`, `os.environ.get`, or `os.environ[...]`."""
    found: set[str] = set()
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            is_os_getenv = (
                node.func.attr == "getenv"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "os"
            )
            is_environ_get = (
                node.func.attr == "get"
                and isinstance(node.func.value, ast.Attribute)
                and node.func.value.attr == "environ"
            )
            if (is_os_getenv or is_environ_get) and node.args:
                arg0 = node.args[0]
                if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                    if arg0.value.startswith("FS_"):
                        found.add(arg0.value)
        elif (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Attribute)
            and node.value.attr == "environ"
            and isinstance(node.slice, ast.Constant)
            and isinstance(node.slice.value, str)
            and node.slice.value.startswith("FS_")
        ):
            found.add(node.slice.value)
    return found


def _parse_env_example_keys(path: Path) -> set[str]:
    keys: set[str] = set()
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if line.startswith("#"):
            line = line.lstrip("#").strip()
        m = re.match(r"^([A-Z][A-Z0-9_]*)=", line)
        if m:
            keys.add(m.group(1))
    return keys


def test_fs_env_vars_match_env_example_via_ast() -> None:
    """Every `FS_*` env var read in production/script code is documented in `.env.example`."""
    documented = _parse_env_example_keys(REPO_ROOT / ".env.example")

    # Positive control: an undocumented `FS_*` lookup must be detected by the AST scanner
    probe_vars = _extract_fs_env_vars_from_source(
        'import os\nx = os.getenv("FS_UNDOCUMENTED_PROBE_VAR")\n'
        'y = os.environ["FS_UNDOCUMENTED_SUBSCRIPT_VAR"]\n'
    )
    assert probe_vars == {"FS_UNDOCUMENTED_PROBE_VAR", "FS_UNDOCUMENTED_SUBSCRIPT_VAR"}
    assert probe_vars - documented == probe_vars

    used: dict[str, list[str]] = {}
    scan_roots = ("bank", "specialists", "model_gateway", "vendor/phone_simulator", "scripts")
    for root in scan_roots:
        root_dir = REPO_ROOT / root
        if not root_dir.is_dir():
            continue
        for py_path in sorted(root_dir.rglob("*.py")):
            rel = py_path.relative_to(REPO_ROOT).as_posix()
            for var_name in _extract_fs_env_vars_from_source(py_path.read_text(encoding="utf-8")):
                used.setdefault(var_name, []).append(rel)

    missing = sorted(var for var in used if var not in documented)
    assert not missing, (
        "Undocumented `FS_*` environment variables found via AST scan (add to `.env.example`):\n"
        + "\n".join(f"  {v}: {', '.join(used[v])}" for v in missing)
    )

