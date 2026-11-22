"""Documentation contract tests (`design/build-plan.md` §7 & §8 Pass D/F).

Verifies:
1. Required five docs (`README.md`, `docs/governance.md`, `docs/architecture.md`,
   `docs/demo-guide.md`, `docs/adding-agents.md`) plus `docs/roadmap.md` exist and stay
   under size caps; deleted docs (`docs/spec.md`, `docs/enrichment.md`, `docs/concepts.md`)
   do not exist.
2. Every governance promise `G1`-`G7` in `README.md` links to at least one existing test
   file under `tests/`, and `README.md` embeds `docs/assets/architecture_card.svg` and
   `docs/images/demo.gif`.
3. `docs/architecture.md` has the zoned Mermaid flowchart and three use-case sequence
   diagrams (`Mermaid` only; zero ASCII box-drawing diagrams across all Markdown files).
4. `docs/governance.md` plainly states that static service/agent keys are shared secrets
   in this demo and names workload identity or mTLS for production.
5. All documentation files agree with live code constants in `bank.common.ids`,
   `bank.common.events`, `bank.common.servicing`, `bank.control_plane.queue`,
   `bank.records.chain`, `config/policy.yaml`, and `config/customers.yaml` — rejecting
   stale header names, stale A2A metadata keys, invalid handoff tags, and stale env vars.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from bank.common.events import AuditEventCreate
from bank.common.ids import (
    HEADER_AGENT_KEY,
    HEADER_APPROVAL,
    HEADER_EGRESS_KEY,
    HEADER_IDEMPOTENCY_STEP,
    HEADER_IDENTITY,
    HEADER_REQUEST_ID,
    META_APPROVAL,
    META_CONVERSATION_ID,
    META_IDENTITY,
    META_REQUEST_ID,
)
from bank.common.servicing import ServiceResult, ServicingPayload
from bank.control_plane.queue import VALID_HANDOFF_TAGS
from bank.records.chain import HASHED_EVENT_FIELDS, TABLE_SIGNED_FIELDS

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
    "ui/README.md": 10_000,
}

DELETED_DOCS: tuple[str, ...] = (
    "docs/spec.md",
    "docs/enrichment.md",
    "docs/concepts.md",
)

FORBIDDEN_STALE_DOC_TOKENS: tuple[str, ...] = (
    "x-fs-approval-token",
    "fs.mode",
    "fs.approval_token",
    "fs.identity_token",
    "fs.customer_id",
    "rate_question",
    "FS_UPSTREAM_MODEL",
    "FS_MODEL_PROVIDER",
    "open_new_account",
    "buildSignedCard",
)

BOX_DRAWING_RE = re.compile(r"[┌┐└┘├┤┬┴┼╔╗╚╝║═]|(?:\+-[-+]{3,}-\+)")
PROMISE_IDS: tuple[str, ...] = ("G1", "G2", "G3", "G4", "G5", "G6", "G7")
MARKDOWN_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)")


def test_required_docs_exist_and_respect_size_caps() -> None:
    for rel_path, max_bytes in REQUIRED_DOCS_WITH_CAPS.items():
        doc = REPO_ROOT / rel_path
        assert doc.is_file(), f"Missing required document: {rel_path}"
        size = doc.stat().st_size
        assert size <= max_bytes, f"{rel_path} exceeds size cap ({size} bytes > {max_bytes} bytes)"

    for removed in DELETED_DOCS:
        assert not (REPO_ROOT / removed).exists(), (
            f"Superseded doc {removed} must be folded into the 5 docs and deleted"
        )


def test_readme_story_hero_and_promises_link_to_existing_tests() -> None:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "docs/assets/architecture_card.svg" in readme
    assert (REPO_ROOT / "docs" / "assets" / "architecture_card.svg").is_file()
    assert "docs/images/demo.gif" in readme
    assert "docs/evidence/live-run-2026-11-09.md" in readme

    lines = readme.splitlines()
    for promise_id in PROMISE_IDS:
        matching_lines = [line for line in lines if re.search(rf"\b{promise_id}\b", line)]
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
    for idx in range(1, 13):
        adr = f"ADR-{idx:03d}"
        assert adr in decisions_text, f"DECISIONS.md must record {adr}"

    # Every ADR (ADR-001 through ADR-012) must document explicit Rejected Options
    adr_sections = re.split(r"(?m)^## (ADR-\d{3}):", decisions_text)
    seen_adrs: dict[str, str] = {
        adr_sections[i]: adr_sections[i + 1] for i in range(1, len(adr_sections) - 1, 2)
    }
    for idx in range(1, 13):
        adr_id = f"ADR-{idx:03d}"
        assert adr_id in seen_adrs, f"Missing section heading for {adr_id} in DECISIONS.md"
        assert "- **Rejected Options:**" in seen_adrs[adr_id], (
            f"{adr_id} in DECISIONS.md must include an explicit '- **Rejected Options:**' bullet"
        )

    # Root governance spine docs must not contain Unicode em-dashes (`\u2014`)
    for rel in ("AGENTS.md", "DECISIONS.md", "CRITICAL.md"):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "\u2014" not in text, f"{rel} contains forbidden Unicode em-dash ('\\u2014')"


def test_docs_match_live_code_headers_metadata_tags_and_configs() -> None:
    assert "mode" in ServicingPayload.model_fields
    assert "errors" in ServiceResult.model_fields
    assert "type" in AuditEventCreate.model_fields
    assert "seq" in HASHED_EVENT_FIELDS
    assert "retention_purges" in TABLE_SIGNED_FIELDS

    for rel_path in REQUIRED_DOCS_WITH_CAPS:
        content = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
        for stale in FORBIDDEN_STALE_DOC_TOKENS:
            assert stale not in content, (
                f"{rel_path} contains stale/non-existent identifier {stale!r}"
            )

    adding_text = (REPO_ROOT / "docs" / "adding-agents.md").read_text(encoding="utf-8")
    for live_token in (
        HEADER_IDENTITY,
        HEADER_APPROVAL,
        HEADER_AGENT_KEY,
        HEADER_REQUEST_ID,
        HEADER_IDEMPOTENCY_STEP,
        META_IDENTITY,
        META_APPROVAL,
        META_REQUEST_ID,
        META_CONVERSATION_ID,
    ):
        assert live_token in adding_text, (
            f"docs/adding-agents.md must document live constant {live_token!r}"
        )

    gov_text = (REPO_ROOT / "docs" / "governance.md").read_text(encoding="utf-8")
    for tag in VALID_HANDOFF_TAGS:
        assert tag in gov_text, f"docs/governance.md must list valid handoff tag {tag!r}"

    policy_cfg = yaml.safe_load((REPO_ROOT / "config" / "policy.yaml").read_text(encoding="utf-8"))
    for action_name in policy_cfg.get("actions") or {}:
        assert action_name in gov_text, (
            f"docs/governance.md must document policy action {action_name!r}"
        )

    customers_cfg = yaml.safe_load(
        (REPO_ROOT / "config" / "customers.yaml").read_text(encoding="utf-8")
    )
    demo_text = (REPO_ROOT / "docs" / "demo-guide.md").read_text(encoding="utf-8")
    for cust in customers_cfg.get("customers") or []:
        assert cust["username"] in demo_text
        for acc in cust.get("accounts") or []:
            assert acc["account_id"] in demo_text, (
                f"docs/demo-guide.md must list seeded account {acc['account_id']} "
                f"for {cust['username']}"
            )
    assert HEADER_EGRESS_KEY in (REPO_ROOT / "DECISIONS.md").read_text(encoding="utf-8")


def test_readme_test_and_file_counts_match_suite(request: pytest.FixtureRequest) -> None:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    summary_match = re.search(r"\b(\d+)\s+tests\s+across\s+(\d+)\s+files\b", readme)
    assert summary_match is not None, "README.md must state '<N> tests across <M> files'"
    expected_tests = int(summary_match.group(1))
    expected_files = int(summary_match.group(2))

    disk_test_files = sorted(p.resolve() for p in (REPO_ROOT / "tests").rglob("test_*.py"))
    assert len(disk_test_files) == expected_files, (
        f"README.md claims {expected_files} test files, found {len(disk_test_files)}"
    )

    items = list(request.session.items)
    collected_by_file: dict[Path, int] = {}
    for item in items:
        item_path = Path(str(item.path)).resolve()
        collected_by_file[item_path] = collected_by_file.get(item_path, 0) + 1

    if set(disk_test_files).issubset(collected_by_file.keys()):
        assert len(items) == expected_tests, (
            f"README.md claims {expected_tests} tests, pytest collected {len(items)}"
        )
        for line in readme.splitlines():
            if not any(re.search(rf"\b{pid}\b", line) for pid in PROMISE_IDS):
                continue
            ratio_match = re.search(r"\|\s*(\d+)/(\d+)\s+in\b", line)
            assert ratio_match is not None, f"Promise row missing X/Y test count: {line}"
            passed_cnt, total_cnt = int(ratio_match.group(1)), int(ratio_match.group(2))
            assert passed_cnt == total_cnt
            linked = [
                (REPO_ROOT / t.split("#", 1)[0].strip()).resolve()
                for t in MARKDOWN_LINK_RE.findall(line)
                if t.split("#", 1)[0].strip().startswith("tests/")
            ]
            actual_linked = sum(collected_by_file.get(p, 0) for p in linked)
            assert actual_linked == total_cnt, (
                f"Promise row claims {total_cnt} tests in {[p.name for p in linked]}, "
                f"collected {actual_linked}"
            )
