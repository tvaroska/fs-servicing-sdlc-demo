"""Scenario test for the zero-Docker `< 10 s` side-by-side takeover replay CLI (`P0.4`)."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from scripts.demo_cli import format_replay_report, run_demo_replay

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.asyncio
async def test_demo_cli_replays_compound_takeover_and_passes_audit_under_10s() -> None:
    """In-process ASGI + SQLite 6-turn replay exits clean with `AUDIT PASS` in `< 10 s`."""
    result = await run_demo_replay()
    assert result["verdict"] == "AUDIT PASS"
    assert result["elapsed_seconds"] < 10.0
    assert len(result["turns"]) == 6
    assert len(result["blocked_bypasses"]) == 2
    assert any("HTTP 403" in b for b in result["blocked_bypasses"])
    assert any("HTTP 409" in b for b in result["blocked_bypasses"])
    assert "Closed checking ending 1001" in result["final_response"]
    assert "$5,200.00 transferred to savings ending 1002" in result["final_response"]

    audit = result["audit"]
    assert audit["passed"] is True
    assert audit["chain_valid"] is True
    assert audit["anchors_valid"] is True
    assert audit["logs_agree"] is True
    assert audit["missing_approvals_count"] == 0
    assert audit["overshared_fields_count"] == 0
    assert audit["blocked_bypasses"] >= 2

    rendered = format_replay_report(result)
    assert "AUDIT PASS" in rendered
    assert "rules-in-agent" in rendered
    assert "rules-in-code" in rendered


def test_demo_cli_module_entrypoint_exits_zero_with_audit_pass() -> None:
    """Running `python -m scripts.demo_cli --json` succeeds cold with zero Docker."""
    started = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, "-m", "scripts.demo_cli", "--json"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    elapsed = time.perf_counter() - started
    assert proc.returncode == 0, f"demo_cli failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    payload = json.loads(proc.stdout)
    assert payload["verdict"] == "AUDIT PASS"
    assert payload["audit"]["passed"] is True
    assert elapsed < 10.0, f"Cold demo_cli run took {elapsed:.2f}s (budget < 10.0s)"
