"""Dedicated anchor writer appending signed chain heads to `data/anchors/anchors.log`."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from bank.common.clients import RecordsClient
from bank.common.events import AnchorWrittenEventData, AuditEventCreate
from bank.common.keys import load_private_key_pem, load_public_key_pem
from bank.records.anchor import append_anchor, get_anchor_log_path
from bank.records.chain import verify_event_signature


async def write_anchor_once(
    *,
    records_client: RecordsClient | httpx.AsyncClient | None = None,
    records_url: str | None = None,
    anchor_path: Path | None = None,
    secrets_dir: Path | None = None,
    records_public_key_pem: bytes | None = None,
    anchor_private_key_pem: bytes | None = None,
    at: str | None = None,
) -> dict[str, Any]:
    """Fetch `/chain-head` from `records`, verify its signature, append anchor, and log event."""
    owned = not isinstance(records_client, RecordsClient) and records_client is None
    rec_typed = RecordsClient.coerce(
        records_client,
        base_url=records_url,
        caller_service="anchor_writer",
        secrets_dir=secrets_dir,
    )
    try:
        head = await rec_typed.get_chain_head(caller_service="anchor_writer")
        rec_pub = records_public_key_pem or load_public_key_pem("records_signing", secrets_dir)
        if not verify_event_signature(head.hash, head.sig, public_key_pem=rec_pub):
            msg = f"Chain head at seq={head.seq} failed records Ed25519 signature verification"
            raise ValueError(msg)

        writer_priv = anchor_private_key_pem or load_private_key_pem("anchor_writer", secrets_dir)
        anchored_at = at or datetime.now(UTC).isoformat().replace("+00:00", "Z")
        entry = append_anchor(
            seq=head.seq,
            head_hash=head.hash,
            sig=head.sig,
            at=anchored_at,
            table_summaries=head.table_summaries,
            anchor_path=get_anchor_log_path(anchor_path),
            anchor_private_key_pem=writer_priv,
            secrets_dir=secrets_dir,
        )
        await rec_typed.append_event(
            AuditEventCreate(
                request_id="req_anchor",
                type="anchor_written",
                data=AnchorWrittenEventData(
                    anchored_seq=head.seq, anchored_hash=head.hash
                ).model_dump(mode="json"),
            ),
            caller_service="anchor_writer",
        )
        return {
            "date": str(entry["anchored_at"])[:10],
            "seq": head.seq,
            "hash": head.hash,
            "sig": head.sig,
            "anchor_sig": str(entry["anchor_sig"]),
            "at": str(entry["anchored_at"]),
        }
    finally:
        if owned:
            await rec_typed.aclose()


async def run_anchor_daemon(
    *,
    records_url: str | None = None,
    anchor_path: Path | None = None,
    interval_seconds: int = 3600,
) -> None:
    """Write an anchor on startup and repeat every `interval_seconds`."""
    await write_anchor_once(records_url=records_url, anchor_path=anchor_path)
    step = max(1, interval_seconds)
    while True:
        await asyncio.sleep(step)
        await write_anchor_once(records_url=records_url, anchor_path=anchor_path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Append signed daily chain-head anchors.")
    parser.add_argument(
        "--records-url",
        default=os.getenv("FS_RECORDS_URL", "http://localhost:8010"),
        help="Base URL of `bank.records`.",
    )
    parser.add_argument(
        "--anchor-path",
        default=None,
        help="Override path to `anchors.log`.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Write a single anchor and exit.",
    )
    args = parser.parse_args(argv)
    target_path = Path(args.anchor_path) if args.anchor_path else None
    interval = max(1, int(os.getenv("FS_ANCHOR_INTERVAL_SECONDS", "3600")))
    if args.once:
        asyncio.run(write_anchor_once(records_url=args.records_url, anchor_path=target_path))
        return 0
    asyncio.run(
        run_anchor_daemon(
            records_url=args.records_url,
            anchor_path=target_path,
            interval_seconds=interval,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
