"""Service-boundary and framework-free contract isolation guard (`P0.1`).

Enforces one explicit import rule per service package across Ports, Adapters and Contracts:
- `bank/common` core contracts (excluding `bank/common/adk/`): never import `google.adk`,
  `google.genai`, `bank.common.adk`, `specialists.*`, `model_gateway`, or sibling bank services.
- `bank/common/adk/`: explicit ADK adapter package; may import `google.adk`, `google.genai`,
  `openai`, and `bank.common`, never sibling bank services or `specialists.*`.
- `bank/egress/`: never imports `specialists.*`, `bank.control_plane`, `bank.core`, `bank.records`,
  `bank.orchestrator`, `bank.channel`, `model_gateway`, or `google.adk`.
- `bank/orchestrator/`: never imports `bank.control_plane`, `bank.core`, `bank.records`,
  `bank.egress`, `bank.channel`, `specialists.*`, or `model_gateway`.
- `bank/channel/`: never imports `bank.orchestrator`, `bank.control_plane`, `bank.core`,
  `bank.records`, `bank.egress`, `specialists.*`, `model_gateway`, or `google.adk`.
- `bank/control_plane/`, `bank/core/`, `bank/records/`: each imports only its own package plus
  framework-free `bank.common` contracts (zero `google.adk`, zero cross-service imports).
- `specialists/*`: each specialist imports only its own package plus `bank.common` (and
  `bank.common.adk` / `google.adk` only for ADK specialists `address_change` and `close_account`).
- `model_gateway/` and `vendor/phone_simulator/`: never import sibling bank services
  or `google.adk`.
"""

from __future__ import annotations

import ast
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
AST_RULES_PATH = REPO_ROOT / "specs" / "ast.rules.yaml"

DYNAMIC_IMPORT = "<dynamic import>"
ESCAPED_RELATIVE_IMPORT = "<escaped relative import>"

SERVICE_ROOTS = ("bank", "specialists", "model_gateway", "vendor/phone_simulator")


@dataclass(frozen=True)
class PackageRule:
    name: str
    allowed_internal_prefixes: tuple[str, ...]
    forbidden_prefixes: tuple[str, ...] = ()
    allow_adk: bool = False


PACKAGE_RULES: dict[str, PackageRule] = {
    "bank_root": PackageRule(
        name="bank_root",
        allowed_internal_prefixes=("bank",),
    ),
    "bank_common_core": PackageRule(
        name="bank_common_core",
        allowed_internal_prefixes=("bank.common",),
        forbidden_prefixes=(
            "bank.common.adk",
            "bank.control_plane",
            "bank.core",
            "bank.records",
            "bank.egress",
            "bank.orchestrator",
            "bank.channel",
            "specialists",
            "model_gateway",
            "google.adk",
            "google.genai",
        ),
        allow_adk=False,
    ),
    "bank_common_adk": PackageRule(
        name="bank_common_adk",
        allowed_internal_prefixes=("bank.common",),
        forbidden_prefixes=(
            "bank.control_plane",
            "bank.core",
            "bank.records",
            "bank.egress",
            "bank.orchestrator",
            "bank.channel",
            "specialists",
            "model_gateway",
        ),
        allow_adk=True,
    ),
    "bank_control_plane": PackageRule(
        name="bank_control_plane",
        allowed_internal_prefixes=("bank.common", "bank.control_plane"),
        forbidden_prefixes=(
            "bank.common.adk",
            "bank.core",
            "bank.records",
            "bank.egress",
            "bank.orchestrator",
            "bank.channel",
            "specialists",
            "model_gateway",
        ),
        allow_adk=False,
    ),
    "bank_core": PackageRule(
        name="bank_core",
        allowed_internal_prefixes=("bank.common", "bank.core"),
        forbidden_prefixes=(
            "bank.common.adk",
            "bank.control_plane",
            "bank.records",
            "bank.egress",
            "bank.orchestrator",
            "bank.channel",
            "specialists",
            "model_gateway",
        ),
        allow_adk=False,
    ),
    "bank_records": PackageRule(
        name="bank_records",
        allowed_internal_prefixes=("bank.common", "bank.records"),
        forbidden_prefixes=(
            "bank.common.adk",
            "bank.control_plane",
            "bank.core",
            "bank.egress",
            "bank.orchestrator",
            "bank.channel",
            "specialists",
            "model_gateway",
        ),
        allow_adk=False,
    ),
    "bank_egress": PackageRule(
        name="bank_egress",
        allowed_internal_prefixes=("bank.common", "bank.egress"),
        forbidden_prefixes=(
            "bank.common.adk",
            "bank.control_plane",
            "bank.core",
            "bank.records",
            "bank.orchestrator",
            "bank.channel",
            "specialists",
            "model_gateway",
        ),
        allow_adk=False,
    ),
    "bank_orchestrator": PackageRule(
        name="bank_orchestrator",
        allowed_internal_prefixes=("bank.common", "bank.orchestrator"),
        forbidden_prefixes=(
            "bank.control_plane",
            "bank.core",
            "bank.records",
            "bank.egress",
            "bank.channel",
            "specialists",
            "model_gateway",
        ),
        allow_adk=True,
    ),
    "bank_channel": PackageRule(
        name="bank_channel",
        allowed_internal_prefixes=("bank.common", "bank.channel"),
        forbidden_prefixes=(
            "bank.common.adk",
            "bank.control_plane",
            "bank.core",
            "bank.records",
            "bank.egress",
            "bank.orchestrator",
            "specialists",
            "model_gateway",
        ),
        allow_adk=False,
    ),
    "specialists_root": PackageRule(
        name="specialists_root",
        allowed_internal_prefixes=("specialists",),
    ),
    "specialist_address_change": PackageRule(
        name="specialist_address_change",
        allowed_internal_prefixes=("bank.common", "specialists.address_change"),
        forbidden_prefixes=(
            "bank.control_plane",
            "bank.core",
            "bank.records",
            "bank.egress",
            "bank.orchestrator",
            "bank.channel",
            "specialists.mail_hold",
            "specialists.open_account",
            "specialists.close_account",
            "model_gateway",
        ),
        allow_adk=True,
    ),
    "specialist_mail_hold": PackageRule(
        name="specialist_mail_hold",
        allowed_internal_prefixes=("bank.common", "specialists.mail_hold"),
        forbidden_prefixes=(
            "bank.common.adk",
            "bank.control_plane",
            "bank.core",
            "bank.records",
            "bank.egress",
            "bank.orchestrator",
            "bank.channel",
            "specialists.address_change",
            "specialists.open_account",
            "specialists.close_account",
            "model_gateway",
        ),
        allow_adk=False,
    ),
    "specialist_open_account": PackageRule(
        name="specialist_open_account",
        allowed_internal_prefixes=("bank.common", "specialists.open_account"),
        forbidden_prefixes=(
            "bank.common.adk",
            "bank.control_plane",
            "bank.core",
            "bank.records",
            "bank.egress",
            "bank.orchestrator",
            "bank.channel",
            "specialists.address_change",
            "specialists.mail_hold",
            "specialists.close_account",
            "model_gateway",
        ),
        allow_adk=False,
    ),
    "specialist_close_account": PackageRule(
        name="specialist_close_account",
        allowed_internal_prefixes=("bank.common", "specialists.close_account"),
        forbidden_prefixes=(
            "bank.control_plane",
            "bank.core",
            "bank.records",
            "bank.egress",
            "bank.orchestrator",
            "bank.channel",
            "specialists.address_change",
            "specialists.mail_hold",
            "specialists.open_account",
            "model_gateway",
        ),
        allow_adk=True,
    ),
    "model_gateway": PackageRule(
        name="model_gateway",
        allowed_internal_prefixes=("bank.common", "model_gateway"),
        forbidden_prefixes=(
            "bank.common.adk",
            "bank.control_plane",
            "bank.core",
            "bank.records",
            "bank.egress",
            "bank.orchestrator",
            "bank.channel",
            "specialists",
        ),
        allow_adk=False,
    ),
    "phone_simulator": PackageRule(
        name="phone_simulator",
        allowed_internal_prefixes=("bank.common", "vendor.phone_simulator"),
        forbidden_prefixes=(
            "bank.common.adk",
            "bank.control_plane",
            "bank.core",
            "bank.records",
            "bank.egress",
            "bank.orchestrator",
            "bank.channel",
            "specialists",
            "model_gateway",
        ),
        allow_adk=False,
    ),
}

_PREFIX_TO_RULE: tuple[tuple[str, str], ...] = (
    ("bank/common/adk/", "bank_common_adk"),
    ("bank/common/", "bank_common_core"),
    ("bank/control_plane/", "bank_control_plane"),
    ("bank/core/", "bank_core"),
    ("bank/records/", "bank_records"),
    ("bank/egress/", "bank_egress"),
    ("bank/orchestrator/", "bank_orchestrator"),
    ("bank/channel/", "bank_channel"),
    ("specialists/address_change/", "specialist_address_change"),
    ("specialists/mail_hold/", "specialist_mail_hold"),
    ("specialists/open_account/", "specialist_open_account"),
    ("specialists/close_account/", "specialist_close_account"),
    ("model_gateway/", "model_gateway"),
    ("vendor/phone_simulator/", "phone_simulator"),
)

_EXACT_TO_RULE: dict[str, str] = {
    "bank/__init__.py": "bank_root",
    "specialists/__init__.py": "specialists_root",
}


def _classify_rel_path(rel_posix: str) -> str:
    if rel_posix in _EXACT_TO_RULE:
        return _EXACT_TO_RULE[rel_posix]
    for prefix, rule_name in _PREFIX_TO_RULE:
        if rel_posix.startswith(prefix):
            return rule_name
    raise AssertionError(f"Unclassified production module path: {rel_posix}")


def _all_service_modules() -> list[Path]:
    found: list[Path] = []
    for root_rel in SERVICE_ROOTS:
        root_dir = REPO_ROOT / root_rel
        for path in sorted(root_dir.rglob("*.py")):
            if "__pycache__" in path.parts or path.name.startswith("."):
                continue
            found.append(path)
    return found


def _dotted_module_name(path: Path) -> str:
    rel = path.relative_to(REPO_ROOT).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _import_targets(source: str, *, module_rel_path: str) -> list[str]:
    pkg_parts = list(Path(module_rel_path).parent.parts)
    targets: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            targets.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                up = node.level - 1
                if up >= len(pkg_parts):
                    targets.append(ESCAPED_RELATIVE_IMPORT)
                    continue
                anchor = ".".join(pkg_parts[: len(pkg_parts) - up])
            else:
                anchor = ""
            base = ".".join(part for part in (anchor, node.module or "") if part)
            targets.append(base)
            targets.extend(f"{base}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Call):
            callee = node.func
            name = callee.attr if isinstance(callee, ast.Attribute) else getattr(callee, "id", "")
            if name in {"import_module", "__import__"}:
                targets.append(DYNAMIC_IMPORT)
    return targets


def _matches_prefix(target: str, prefix: str) -> bool:
    return target == prefix or target.startswith(f"{prefix}.")


def _violations_for_module(source: str, *, module_rel_path: str) -> list[str]:
    rule_name = _classify_rel_path(module_rel_path)
    rule = PACKAGE_RULES[rule_name]
    bad: list[str] = []

    for target in _import_targets(source, module_rel_path=module_rel_path):
        if target in {DYNAMIC_IMPORT, ESCAPED_RELATIVE_IMPORT}:
            bad.append(target)
            continue
        if not rule.allow_adk and (
            _matches_prefix(target, "google.adk") or _matches_prefix(target, "google.genai")
        ):
            bad.append(target)
            continue
        if any(_matches_prefix(target, pfx) for pfx in rule.forbidden_prefixes):
            bad.append(target)
            continue
        top = target.split(".", 1)[0]
        if top in {"bank", "specialists", "model_gateway", "vendor"}:
            if target in {"bank", "specialists", "vendor"}:
                continue
            if not any(_matches_prefix(target, pfx) for pfx in rule.allowed_internal_prefixes):
                bad.append(target)
    return bad


def test_every_service_package_has_one_rule_and_zero_violations() -> None:
    seen_rules: set[str] = set()
    problems: list[str] = []

    for path in _all_service_modules():
        rel_posix = path.relative_to(REPO_ROOT).as_posix()
        rule_name = _classify_rel_path(rel_posix)
        seen_rules.add(rule_name)
        for bad_target in _violations_for_module(
            path.read_text(encoding="utf-8"),
            module_rel_path=rel_posix,
        ):
            problems.append(f"{rel_posix} ({rule_name}) imports forbidden {bad_target}")

    assert seen_rules == set(PACKAGE_RULES), f"Unused rules: {set(PACKAGE_RULES) - seen_rules}"
    assert not problems, "Service-boundary violations:\n" + "\n".join(problems)


@pytest.mark.parametrize(
    ("module_rel_path", "statement"),
    [
        (
            "bank/egress/probe.py",
            "from specialists.address_change.address_check import UspsVerifier",
        ),
        ("bank/egress/probe.py", "from bank.control_plane.policy import PolicyEngine"),
        ("bank/egress/probe.py", "from ..control_plane import policy"),
        ("bank/egress/probe.py", "from google.adk.runners import Runner"),
        ("bank/orchestrator/probe.py", "from bank.control_plane.policy import PolicyEngine"),
        ("bank/orchestrator/probe.py", "from ..control_plane import store"),
        (
            "bank/orchestrator/probe.py",
            "from specialists.mail_hold.service import handle_mail_hold",
        ),
        ("bank/channel/probe.py", "from bank.orchestrator.templates import format_otp_lockout"),
        ("bank/channel/probe.py", "from ..orchestrator import dispatch"),
        ("bank/channel/probe.py", "from google.adk.agents import LlmAgent"),
        ("bank/common/probe.py", "from google.adk.runners import Runner"),
        ("bank/common/probe.py", "from google.adk.models.lite_llm import LiteLlm"),
        ("bank/common/probe.py", "from bank.common.adk.llm import build_litellm_model"),
        ("bank/common/probe.py", "from .adk import build_litellm_model"),
        ("bank/core/probe.py", "from bank.records.store import RecordsStore"),
        ("bank/records/probe.py", "from bank.control_plane.store import ControlPlaneStore"),
        ("bank/control_plane/probe.py", "from bank.core.store import CoreStore"),
        ("specialists/mail_hold/probe.py", "from google.adk.runners import Runner"),
        ("specialists/mail_hold/probe.py", "from bank.common.adk.llm import build_litellm_model"),
        ("specialists/open_account/probe.py", "from bank.core.store import CoreStore"),
        ("specialists/open_account/probe.py", "from google.adk.workflow import Workflow"),
        ("bank/egress/probe.py", "import importlib\nimportlib.import_module('bank.control_plane')"),
        ("bank/channel/probe.py", "__import__('bank.orchestrator')"),
    ],
)
def test_isolation_guard_catches_forbidden_cross_service_and_framework_imports(
    module_rel_path: str,
    statement: str,
) -> None:
    assert _violations_for_module(statement, module_rel_path=module_rel_path), (
        f"Expected violation for {module_rel_path}: {statement}"
    )


@pytest.mark.parametrize(
    ("module_rel_path", "statement"),
    [
        ("bank/egress/probe.py", "from bank.common.policy import load_policy_config"),
        ("bank/egress/probe.py", "from bank.common.address import USPS_BASE_URL, FixtureVerifier"),
        ("bank/orchestrator/probe.py", "from bank.common.policy import load_policy_config"),
        ("bank/orchestrator/probe.py", "from bank.common.adk.llm import build_litellm_model"),
        ("bank/channel/probe.py", "from bank.common.templates import format_otp_lockout"),
        ("bank/common/probe.py", "from pydantic import BaseModel"),
        ("bank/common/adk/probe.py", "from google.adk.runners import Runner"),
        (
            "specialists/mail_hold/probe.py",
            "from bank.common.a2a_server import create_servicing_app",
        ),
        (
            "specialists/address_change/probe.py",
            "from bank.common.adk import AdkServicingAgentExecutor",
        ),
        ("specialists/close_account/probe.py", "from google.adk.workflow import Workflow"),
    ],
)
def test_isolation_guard_allows_declared_ports_adapters_and_contracts(
    module_rel_path: str,
    statement: str,
) -> None:
    assert not _violations_for_module(statement, module_rel_path=module_rel_path), (
        f"Unexpected violation for {module_rel_path}: {statement}"
    )


def test_ast_grep_and_python_guards_both_catch_service_boundary_probes(tmp_path: Path) -> None:
    ast_grep = shutil.which("ast-grep") or str(Path.home() / ".local" / "bin" / "ast-grep")
    if not Path(ast_grep).is_file():
        pytest.skip("ast-grep binary not installed on this runner")

    probes = (
        (
            "bank/egress/probe.py",
            "from specialists.address_change.address_check import UspsVerifier\n",
        ),
        ("bank/egress/probe.py", "from bank.control_plane.policy import PolicyEngine\n"),
        ("bank/orchestrator/probe.py", "from bank.control_plane.policy import PolicyEngine\n"),
        ("bank/channel/probe.py", "from bank.orchestrator.templates import format_otp_lockout\n"),
        ("bank/common/probe.py", "from google.adk.runners import Runner\n"),
        ("bank/common/probe.py", "from bank.common.adk.llm import build_litellm_model\n"),
        ("specialists/mail_hold/probe.py", "from bank.core import server\n"),
    )
    for rel_path, bad_import in probes:
        probe_file = tmp_path / rel_path
        probe_file.parent.mkdir(parents=True, exist_ok=True)
        probe_file.write_text(bad_import, encoding="utf-8")
        assert _violations_for_module(bad_import, module_rel_path=rel_path)

        res = subprocess.run(
            [ast_grep, "scan", "--rule", str(AST_RULES_PATH), "."],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 1, f"ast-grep missed {rel_path}: {bad_import!r}\n{res.stdout}"
        probe_file.unlink()


def test_importing_framework_free_contracts_and_non_adk_specialists_never_loads_adk() -> None:
    """Verify at runtime that framework-free contracts and non-ADK specialists skip ADK."""
    pure_modules = [
        _dotted_module_name(path)
        for path in _all_service_modules()
        if _classify_rel_path(path.relative_to(REPO_ROOT).as_posix())
        in {
            "bank_common_core",
            "bank_control_plane",
            "bank_core",
            "bank_records",
            "bank_egress",
            "bank_channel",
            "specialist_mail_hold",
            "specialist_open_account",
        }
    ]
    probe = (
        "import sys\n"
        + "".join(f"import {mod}\n" for mod in pure_modules)
        + "loaded = sorted(m for m in sys.modules if m == 'google.adk' "
        "or m.startswith(('google.adk.', 'bank.common.adk')))\n"
        "print(loaded)\n"
    )
    result = subprocess.run(
        [sys.executable, "-B", "-c", probe],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "[]", (
        f"Framework-free modules transitively loaded ADK: {result.stdout.strip()}"
    )
