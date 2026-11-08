#!/usr/bin/env python3
"""Generate Ed25519 keypairs and static key manifests under `secrets/` (Build Plan §3.10)."""

from __future__ import annotations

import argparse
from pathlib import Path

from bank.common.keys import write_all_keys


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate Springfield Savings key material.")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Target secrets directory (defaults to FS_SECRETS_DIR or <repo>/secrets).",
    )
    args = parser.parse_args()
    out = write_all_keys(args.output_dir)
    print(f"Generated Ed25519 keys and static service/agent/model manifests in {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
