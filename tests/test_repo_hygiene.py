"""Repository hygiene, governance spine, link integrity, and air-gap tests (`ADR-005`)."""

from __future__ import annotations

import json
import re
import struct
import subprocess
from pathlib import Path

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


def _iter_repo_files():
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
                broken.append(
                    f"{md_path.relative_to(REPO_ROOT).as_posix()} -> {raw_target}"
                )

    assert not broken, "Broken relative Markdown links:\n" + "\n".join(broken)


def test_demo_screenshots_exist_and_have_valid_dimensions() -> None:
    images_dir = REPO_ROOT / "docs" / "images"
    expected_pngs = [
        "01-sign-in.png",
        "02-uc1-card-freeze-chat.png",
        "03-services-catalog-forms.png",
        "04-uc2-open-savings-disclosure.png",
        "05-uc3-moving-otp-and-notices.png",
        "06-priya-queue-callback-gate.png",
        "07-catalog-broad-scope-review.png",
        "08-auditor-scorecard.png",
        "09-request-audit-timeline.png",
    ]
    pngs = sorted(p.name for p in images_dir.glob("*.png"))
    assert pngs == expected_pngs, (
        f"Expected Pass D scripted PNGs {expected_pngs}, found {pngs}"
    )
    for png_name in expected_pngs:
        png = images_dir / png_name
        raw = png.read_bytes()
        assert raw[:8] == b"\x89PNG\r\n\x1a\n", f"Invalid PNG header: {png.name}"
        width, height = struct.unpack(">II", raw[16:24])
        assert (width, height) == (1280, 800), (
            f"{png.name} must be 1280x800, got {width}x{height}"
        )
        assert b"Pel" + b"ham" not in raw, f"Metadata leak in {png.name}"
        assert b"Col" + b"onial" not in raw, f"Metadata leak in {png.name}"

    gif = images_dir / "demo.gif"
    assert gif.is_file(), "Missing animated docs/images/demo.gif"
    gif_raw = gif.read_bytes()
    assert gif_raw[:6] in {b"GIF89a", b"GIF87a"}, "Invalid GIF header in demo.gif"
    gif_w, gif_h = struct.unpack("<HH", gif_raw[6:10])
    assert (gif_w, gif_h) == (1280, 800), (
        f"demo.gif must be 1280x800, got {gif_w}x{gif_h}"
    )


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
    compose_data = yaml.safe_load(
        (REPO_ROOT / "docker-compose.yaml").read_text(encoding="utf-8")
    )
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
    assert (
        REPO_ROOT / "ui" / "src" / "app" / "api" / "staff" / "[...path]" / "route.ts"
    ).is_file()
    queue_page = (
        REPO_ROOT / "ui" / "src" / "app" / "staff" / "queue" / "page.tsx"
    ).read_text(encoding="utf-8")
    assert "Log the call-back first." in queue_page


def test_compose_secret_mounts_least_privilege() -> None:
    """Verify every compose service mounts only its own keys (Fix 2)."""
    compose_data = yaml.safe_load(
        (REPO_ROOT / "docker-compose.yaml").read_text(encoding="utf-8")
    )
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




