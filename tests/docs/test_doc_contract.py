"""Documentation contract tests (`design/build-plan.md` §7 & §8 Pass D Step 4).

Verifies:
1. Required five docs (`README.md`, `docs/governance.md`, `docs/architecture.md`,
   `docs/demo-guide.md`, `docs/adding-agents.md`) plus `docs/roadmap.md` exist and stay
   under size caps; deleted docs (`docs/spec.md`, `docs/enrichment.md`, `docs/concepts.md`)
   do not exist.
2. Every governance promise `G1`-`G7` in `README.md` links to at least one existing test
   file under `tests/`.
3. `docs/architecture.md` has the zoned Mermaid flowchart and three use-case sequence
   diagrams (`Mermaid` only; zero ASCII box-drawing diagrams across all Markdown files).
4. `docs/governance.md` plainly states that static service/agent keys are shared secrets
   in this demo and names workload identity or mTLS for production.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent

REQUIRED_DOCS_WITH_CAPS: dict[str, int] = {
    "README.md": 25_000,
    "docs/governance.md": 25_000,
    "docs/architecture.md": 25_000,
    "docs/demo-guide.md": 25_000,
    "docs/adding-agents.md": 25_000,
    "docs/roadmap.md": 15_000,
    "CRITICAL.md": 5_000,
    "DECISIONS.md": 25_000,
    "AGENTS.md": 24_000,
}

DELETED_DOCS: tuple[str, ...] = (
    "docs/spec.md",
    "docs/enrichment.md",
    "docs/concepts.md",
)

BOX_DRAWING_RE = re.compile(r"[┌┐└┘├┤┬┴┼╔╗╚╝║═]|(?:\+-[-+]{3,}-\+)")
PROMISE_IDS: tuple[str, ...] = ("G1", "G2", "G3", "G4", "G5", "G6", "G7")
MARKDOWN_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)")


def test_required_docs_exist_and_respect_size_caps() -> None:
    for rel_path, max_bytes in REQUIRED_DOCS_WITH_CAPS.items():
        doc = REPO_ROOT / rel_path
        assert doc.is_file(), f"Missing required document: {rel_path}"
        size = doc.stat().st_size
        assert size <= max_bytes, (
            f"{rel_path} exceeds size cap ({size} bytes > {max_bytes} bytes)"
        )

    for removed in DELETED_DOCS:
        assert not (REPO_ROOT / removed).exists(), (
            f"Superseded doc {removed} must be folded into the 5 docs and deleted"
        )


def test_readme_promises_link_to_existing_tests() -> None:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    lines = readme.splitlines()

    for promise_id in PROMISE_IDS:
        matching_lines = [
            line for line in lines if re.search(rf"\b{promise_id}\b", line)
        ]
        assert matching_lines, f"README.md is missing governance promise {promise_id}"

        linked_tests: list[Path] = []
        for line in matching_lines:
            for target in MARKDOWN_LINK_RE.findall(line):
                clean = target.split("#", 1)[0].strip()
                if clean.startswith("tests/") and clean.endswith(".py"):
                    linked_tests.append(REPO_ROOT / clean)

        assert linked_tests, (
            f"Promise {promise_id} in README.md must link to at least one test file under tests/"
        )
        for test_path in linked_tests:
            assert test_path.is_file(), (
                f"Promise {promise_id} links to missing test file: "
                f"{test_path.relative_to(REPO_ROOT).as_posix()}"
            )


def test_diagrams_are_mermaid_only_and_architecture_has_four_diagrams() -> None:
    arch_text = (REPO_ROOT / "docs" / "architecture.md").read_text(encoding="utf-8")
    mermaid_blocks = re.findall(r"```mermaid\s*\n(.*?)```", arch_text, flags=re.DOTALL)
    assert len(mermaid_blocks) >= 4, (
        f"docs/architecture.md must have 1 zoned diagram + 3 sequence diagrams, "
        f"found {len(mermaid_blocks)}"
    )
    flowcharts = [b for b in mermaid_blocks if b.lstrip().startswith("flowchart")]
    sequences = [b for b in mermaid_blocks if b.lstrip().startswith("sequenceDiagram")]
    assert len(flowcharts) >= 1, "docs/architecture.md must include a zoned flowchart"
    assert len(sequences) >= 3, "docs/architecture.md must include 3 sequenceDiagram blocks"

    md_files = [REPO_ROOT / rel for rel in REQUIRED_DOCS_WITH_CAPS]
    ascii_offenders: list[str] = []
    for md_path in md_files:
        content = md_path.read_text(encoding="utf-8")
        if BOX_DRAWING_RE.search(content):
            ascii_offenders.append(md_path.relative_to(REPO_ROOT).as_posix())
    assert not ascii_offenders, (
        f"ASCII box-drawing diagrams are forbidden (use Mermaid): {ascii_offenders}"
    )


def test_governance_documents_shared_secret_tradeoff_and_critical_invariants() -> None:
    gov_text = (REPO_ROOT / "docs" / "governance.md").read_text(encoding="utf-8").lower()
    assert "shared secret" in gov_text, (
        "docs/governance.md must state plainly that service/agent keys are shared secrets"
    )
    assert "workload identity" in gov_text or "mtls" in gov_text, (
        "docs/governance.md must name workload identity or mTLS as the production replacement"
    )

    crit_text = (REPO_ROOT / "CRITICAL.md").read_text(encoding="utf-8").lower()
    for phrase in (
        "identity",
        "approval",
        "two doors",
        "append-only",
        "model",
        "synthetic",
    ):
        assert phrase in crit_text, f"CRITICAL.md must cover invariant keyword {phrase!r}"

    decisions_text = (REPO_ROOT / "DECISIONS.md").read_text(encoding="utf-8")
    for adr in ("ADR-006", "ADR-007", "ADR-008", "ADR-009", "ADR-010", "ADR-011"):
        assert adr in decisions_text, f"DECISIONS.md must record {adr}"
