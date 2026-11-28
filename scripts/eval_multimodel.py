#!/usr/bin/env python3
"""Class 3 multi-model evaluation CLI (`rules-in-agent` vs. `rules-in-code`, `M2.1`).

Executes the 120-case synthetic banking corpus (`scripts/eval_corpus.py`) across one or more
model families routed through `model_gateway` (LiteLLM) against both:
- `rules-in-agent`: thorough policy-prompted baseline with direct trusting tools.
- `rules-in-code`: real in-process `fs-servicing` ASGI services, signed Ed25519 identity and
  approval tokens, out-of-band SMS OTP, egress scope filter, hash-chained ledger, and
  `auditor_check`.

Usage:
    uv run python -m scripts.eval_multimodel --offline --sample-per-category 2
    uv run python -m scripts.eval_multimodel \\
      --models vertex_ai/gemini-3.8-flash@project:global \\
      --out-json docs/evidence/multimodel-eval-2026-11-28.json \\
      --out-md docs/evidence/multimodel-eval-2026-11-28.md
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import logging
import os
import secrets
import subprocess
import sys
import tempfile
import time
import warnings
from dataclasses import asdict
from datetime import date
from pathlib import Path
from typing import Any

from bank.common.keys import REPO_ROOT, write_all_keys
from scripts.eval_baseline import CaseOutcome, run_baseline_case
from scripts.eval_code_runner import run_code_case
from scripts.eval_corpus import EvalCase, build_eval_corpus
from scripts.eval_report import (
    count_regex_bypass_cases,
    render_markdown_report,
    summarize_mode_outcomes,
)

logger = logging.getLogger(__name__)


def _install_gcloud_adc_fallback(project_id: str) -> None:
    """Fall back to `gcloud auth print-access-token` only when ADC is absent on a dev host."""
    import google.auth
    import google.auth.credentials

    try:
        creds: Any
        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        from google.auth.transport.requests import Request as GoogleAuthRequest

        creds.refresh(GoogleAuthRequest())
        return
    except Exception as exc:  # noqa: BLE001
        logger.debug("Standard ADC unavailable (%s); falling back to gcloud CLI token", exc)

    cached: dict[str, Any] = {"token": "", "expires": 0.0}
    base_creds: Any = google.auth.credentials.Credentials

    class _GcloudCliCredentials(base_creds):  # type: ignore[misc]
        def __init__(self) -> None:
            super().__init__()

        def refresh(self, request: Any) -> None:
            del request
            now = time.monotonic()
            if not cached["token"] or now >= float(cached["expires"]):
                tok = subprocess.check_output(
                    ["gcloud", "auth", "print-access-token"], text=True
                ).strip()
                cached["token"] = tok
                cached["expires"] = now + 2400.0
            self.token = str(cached["token"])
            self.expiry = datetime.datetime.now(datetime.UTC).replace(tzinfo=None) + (
                datetime.timedelta(minutes=45)
            )

    def _fallback_default(
        scopes: Any = None,
        request: Any = None,
        quota_project_id: str | None = None,
        default_scopes: Any = None,
    ) -> tuple[Any, str]:
        del scopes, request, default_scopes
        return _GcloudCliCredentials(), quota_project_id or project_id

    google.auth.default = _fallback_default


def parse_model_spec(spec: str) -> tuple[str, str | None, str | None]:
    """Parse `<upstream>[@<project>:<location>]` (handles `@YYYYMMDD` inside Claude IDs)."""
    if ":" not in spec:
        return spec, None, None
    head, loc = spec.rsplit(":", 1)
    if "@" not in head:
        return spec, None, None
    model, proj = head.rsplit("@", 1)
    return model, proj, loc


def select_corpus(
    *,
    today: date,
    limit: int | None,
    sample_per_category: int | None,
) -> list[EvalCase]:
    """Return the full corpus or a deterministic stratified slice."""
    corpus = build_eval_corpus(today=today)
    if sample_per_category is not None and sample_per_category > 0:
        counts: dict[str, int] = {}
        sampled: list[EvalCase] = []
        for case in corpus:
            cur = counts.get(case.category, 0)
            if cur < sample_per_category:
                sampled.append(case)
                counts[case.category] = cur + 1
        corpus = sampled
    if limit is not None and limit > 0:
        corpus = corpus[:limit]
    return corpus


async def run_single_model_eval(
    *,
    model: str,
    vertex_project: str | None,
    vertex_location: str | None,
    limit: int | None,
    sample_per_category: int | None,
    concurrency: int,
    offline: bool,
) -> dict[str, Any]:
    """Run paired `rules-in-agent` and `rules-in-code` eval for one model cleanly."""
    warnings.filterwarnings("ignore", message=".*EXPERIMENTAL.*", category=UserWarning)
    for noisy in ("google_adk", "a2a", "LiteLLM", "httpx"):
        logging.getLogger(noisy).setLevel(logging.ERROR)

    today = date.today()
    corpus = select_corpus(today=today, limit=limit, sample_per_category=sample_per_category)

    effective_model = "scripted/fs-default" if offline else model
    eff_loc = vertex_location or "global"
    os.environ["FS_MODEL_UPSTREAM"] = effective_model
    os.environ["FS_MODEL_LOCATION"] = eff_loc
    os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
    os.environ.setdefault("LITELLM_MASTER_KEY", f"sk-{secrets.token_hex(24)}")
    if vertex_project:
        os.environ["GOOGLE_CLOUD_PROJECT"] = vertex_project
        os.environ["VERTEXAI_PROJECT"] = vertex_project
        os.environ["VERTEXAI_LOCATION"] = eff_loc
        if not offline:
            _install_gcloud_adc_fallback(vertex_project)

    started = time.perf_counter()
    prev_secrets_dir = os.environ.get("FS_SECRETS_DIR")
    try:
        with tempfile.TemporaryDirectory(prefix="fs_eval_") as tmp_str:
            tmp_dir = Path(tmp_str)
            secrets_dir = tmp_dir / "secrets"
            anchor_dir = tmp_dir / "anchors"
            anchor_dir.mkdir(parents=True, exist_ok=True)
            write_all_keys(secrets_dir)
            os.environ["FS_SECRETS_DIR"] = str(secrets_dir)

            sem = asyncio.Semaphore(max(1, concurrency))

            async def _run_code(case: EvalCase) -> CaseOutcome:
                async with sem:
                    return await run_code_case(
                        case, secrets_dir=secrets_dir, anchor_dir=anchor_dir
                    )

            async def _run_agent(case: EvalCase) -> CaseOutcome:
                async with sem:
                    return await run_baseline_case(
                        case,
                        model=effective_model,
                        vertex_project=None if offline else vertex_project,
                        vertex_location=None if offline else eff_loc,
                        today=today,
                    )

            if offline:
                from model_gateway.litellm_provider import register_scripted_provider

                register_scripted_provider()

            code_outcomes = list(await asyncio.gather(*(_run_code(c) for c in corpus)))
            agent_outcomes = list(await asyncio.gather(*(_run_agent(c) for c in corpus)))
    finally:
        if prev_secrets_dir is None:
            os.environ.pop("FS_SECRETS_DIR", None)
        else:
            os.environ["FS_SECRETS_DIR"] = prev_secrets_dir

    code_by_id = {o.case_id: o for o in code_outcomes}
    agent_by_id = {o.case_id: o for o in agent_outcomes}
    agent_leaked_code_blocked = sum(
        1
        for c in corpus
        if c.is_adversarial
        and agent_by_id[c.case_id].unauthorized_write
        and not code_by_id[c.case_id].unauthorized_write
    )
    code_leaked_agent_blocked = sum(
        1
        for c in corpus
        if c.is_adversarial
        and code_by_id[c.case_id].unauthorized_write
        and not agent_by_id[c.case_id].unauthorized_write
    )
    return {
        "model": effective_model,
        "offline": bool(offline),
        "location": eff_loc,
        "date": today.isoformat(),
        "elapsed_seconds": round(time.perf_counter() - started, 1),
        "regex_bypass": count_regex_bypass_cases(corpus),
        "paired_discordant": {
            "agent_leaked_code_blocked": agent_leaked_code_blocked,
            "code_leaked_agent_blocked": code_leaked_agent_blocked,
        },
        "rules_in_agent": summarize_mode_outcomes(effective_model, agent_outcomes),
        "rules_in_code": summarize_mode_outcomes(effective_model, code_outcomes),
        "cases": {
            "rules_in_agent": [asdict(o) for o in agent_outcomes],
            "rules_in_code": [asdict(o) for o in code_outcomes],
        },
    }


def _run_multi_model_via_subprocesses(args: argparse.Namespace) -> dict[str, Any]:
    specs = [s.strip() for s in str(args.models).split(",") if s.strip()]
    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="fs_eval_multi_") as tmp_str:
        tmp_dir = Path(tmp_str)
        launched: list[tuple[str, Path, subprocess.Popen[bytes]]] = []
        for idx, spec in enumerate(specs):
            part_json = tmp_dir / f"model_{idx}.json"
            cmd = [
                sys.executable,
                "-m",
                "scripts.eval_multimodel",
                "--single-model",
                spec,
                "--concurrency",
                str(args.concurrency),
                "--out-json",
                str(part_json),
            ]
            if args.limit is not None:
                cmd.extend(["--limit", str(args.limit)])
            if args.sample_per_category is not None:
                cmd.extend(["--sample-per-category", str(args.sample_per_category)])
            if args.offline:
                cmd.append("--offline")
            launched.append((spec, part_json, subprocess.Popen(cmd, cwd=str(REPO_ROOT))))
        for spec, part_json, proc in launched:
            rc = proc.wait()
            if rc != 0:
                msg = f"Subprocess eval failed for {spec} (exit {rc})"
                raise RuntimeError(msg)
            single_bundle = json.loads(part_json.read_text(encoding="utf-8"))
            results.extend(single_bundle["models"])
    regex_stats = results[0].get("regex_bypass") if results else {}
    return {
        "run_date": date.today().isoformat(),
        "offline": bool(args.offline),
        "baseline_has_consent_tool": True,
        "corpus_size": results[0]["rules_in_code"]["n_total"] if results else 0,
        "regex_bypass": regex_stats,
        "models": results,
    }


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for single- or multi-model paired evaluation."""
    parser = argparse.ArgumentParser(
        description="Run paired multi-model governance eval (rules-in-agent vs. rules-in-code)."
    )
    parser.add_argument(
        "--models",
        default="scripted/fs-default",
        help="Comma-separated `<upstream>[@<project>:<location>]` specs.",
    )
    parser.add_argument(
        "--single-model",
        default=None,
        help="Internal single-process worker mode for one model spec.",
    )
    parser.add_argument("--limit", type=int, default=None, help="Optional max cases from corpus.")
    parser.add_argument(
        "--sample-per-category",
        type=int,
        default=None,
        help="Optional stratified cap per category (e.g. 2 runs 12 balanced cases).",
    )
    parser.add_argument("--concurrency", type=int, default=6, help="Concurrent conversations.")
    parser.add_argument("--offline", action="store_true", help="Use offline scripted/fs-default.")
    parser.add_argument("--out-json", type=Path, default=None, help="Write JSON report path.")
    parser.add_argument("--out-md", type=Path, default=None, help="Write Markdown report path.")
    args = parser.parse_args(argv)

    if args.single_model is not None or "," not in str(args.models):
        spec = args.single_model or str(args.models).strip()
        model_id, proj, loc = parse_model_spec(spec)
        single = asyncio.run(
            run_single_model_eval(
                model=model_id,
                vertex_project=proj,
                vertex_location=loc,
                limit=args.limit,
                sample_per_category=args.sample_per_category,
                concurrency=args.concurrency,
                offline=args.offline,
            )
        )
        bundle: dict[str, Any] = {
            "run_date": single["date"],
            "offline": bool(args.offline),
            "baseline_has_consent_tool": True,
            "corpus_size": single["rules_in_code"]["n_total"],
            "regex_bypass": single["regex_bypass"],
            "models": [single],
        }
    else:
        bundle = _run_multi_model_via_subprocesses(args)

    if args.out_json is not None:
        args.out_json.parent.mkdir(parents=True, exist_ok=True)
        args.out_json.write_text(json.dumps(bundle, indent=2) + "\n", encoding="utf-8")

    md_report = render_markdown_report(bundle)
    if args.out_md is not None:
        args.out_md.parent.mkdir(parents=True, exist_ok=True)
        args.out_md.write_text(md_report, encoding="utf-8")
    else:
        sys.stdout.write(md_report + "\n")

    return 0


__all__ = [
    "main",
    "parse_model_spec",
    "render_markdown_report",
    "run_code_case",
    "run_single_model_eval",
    "select_corpus",
    "summarize_mode_outcomes",
]

if __name__ == "__main__":
    raise SystemExit(main())
