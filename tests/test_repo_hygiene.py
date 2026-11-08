"""Repository hygiene, governance spine, link integrity, and air-gap tests (`ADR-005`)."""

from __future__ import annotations

import re
import struct
import subprocess
from pathlib import Path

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
    pngs = sorted(images_dir.glob("*.png"))
    assert len(pngs) == 11, f"Expected 11 demo screenshots, found {len(pngs)}"
    for png in pngs:
        raw = png.read_bytes()
        assert raw[:8] == b"\x89PNG\r\n\x1a\n", f"Invalid PNG header: {png.name}"
        width, height = struct.unpack(">II", raw[16:24])
        assert (width, height) == (1280, 800), (
            f"{png.name} must be 1280x800, got {width}x{height}"
        )
        assert b"Pel" + b"ham" not in raw, f"Metadata leak in {png.name}"
        assert b"Col" + b"onial" not in raw, f"Metadata leak in {png.name}"
