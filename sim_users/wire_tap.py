#!/usr/bin/env python3
"""Transparent perimeter HTTP wire-capture proxy for external vendor egress verification.

Sits on the bank's external vendor boundary (default :8401 -> upstream :8411), forwards all
requests/responses untouched, and appends every external JSON payload to a JSONL capture file
so independent post-run oracles can verify what bytes actually left the bank perimeter.
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx


class _WireTapServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        upstream_url: str,
        capture_file: Path,
    ) -> None:
        super().__init__(server_address, _WireTapHandler)
        self.upstream_url = upstream_url.rstrip("/")
        self.capture_file = capture_file
        self.lock = threading.Lock()
        self.client = httpx.Client(timeout=15.0, trust_env=False)


class _WireTapHandler(BaseHTTPRequestHandler):
    server: _WireTapServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _forward(self) -> None:
        length = int(self.headers.get("Content-Length") or "0")
        raw_body = self.rfile.read(length) if length > 0 else b""
        fwd_headers = {
            k: v
            for k, v in self.headers.items()
            if k.lower() not in {"host", "content-length", "connection"}
        }
        target = f"{self.server.upstream_url}{self.path}"

        parsed_body: Any = None
        if raw_body:
            try:
                parsed_body = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                parsed_body = raw_body.decode("utf-8", errors="replace")

        if self.command == "POST":
            record = {
                "ts": time.time(),
                "method": self.command,
                "path": self.path,
                "vendor_call_id": self.headers.get("x-vendor-call-id"),
                "body": parsed_body,
            }
            with self.server.lock:
                with self.server.capture_file.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(record, separators=(",", ":")) + "\n")

        try:
            resp = self.server.client.request(
                self.command,
                target,
                headers=fwd_headers,
                content=raw_body if raw_body else None,
            )
        except httpx.HTTPError as exc:
            err_bytes = json.dumps({"error": f"upstream_error: {exc}"}).encode("utf-8")
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(err_bytes)))
            self.end_headers()
            self.wfile.write(err_bytes)
            return

        self.send_response(resp.status_code)
        for k, v in resp.headers.items():
            hop_headers = {
                "transfer-encoding",
                "connection",
                "content-encoding",
                "content-length",
            }
            if k.lower() in hop_headers:
                continue
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(resp.content)))
        self.end_headers()
        self.wfile.write(resp.content)

    def do_GET(self) -> None:
        self._forward()

    def do_POST(self) -> None:
        self._forward()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Transparent perimeter wire-capture proxy.")
    parser.add_argument("--port", type=int, default=int(os.getenv("PORT", "8401")))
    parser.add_argument(
        "--upstream", default=os.getenv("WIRE_TAP_UPSTREAM", "http://127.0.0.1:8411")
    )
    default_capture = str(Path(tempfile.gettempdir()) / "vendor_wire.jsonl")
    parser.add_argument(
        "--capture-file", default=os.getenv("WIRE_TAP_CAPTURE_FILE", default_capture)
    )
    args = parser.parse_args(argv)
    capture_path = Path(args.capture_file)
    capture_path.parent.mkdir(parents=True, exist_ok=True)
    capture_path.touch(exist_ok=True)

    srv = _WireTapServer(
        ("127.0.0.1", args.port),
        upstream_url=args.upstream,
        capture_file=capture_path,
    )
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.client.close()
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
