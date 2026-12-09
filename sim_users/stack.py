"""Zero-Docker 15-service local stack lifecycle manager for end-user simulation."""

from __future__ import annotations

import os
import secrets
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent


@dataclass
class RunningStack:
    tmp_dir: Path
    secrets_dir: Path
    logs_dir: Path
    wire_capture_path: Path
    card_store_path: Path
    anchor_path: Path
    env: dict[str, str]
    repo_py: str
    mail_hold_impl: str
    _procs: list[subprocess.Popen[bytes]]
    _log_handles: list[Any]
    _card_vendor_proc: subprocess.Popen[bytes] | None = None

    def upgrade_card_vendor_to_v2(self) -> None:
        """Restart upstream TypeScript card-vendor on :8411 in v2 mode preserving store state."""
        if self._card_vendor_proc is not None and self._card_vendor_proc.poll() is None:
            self._card_vendor_proc.terminate()
            try:
                self._card_vendor_proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                self._card_vendor_proc.kill()
        node_bin = shutil.which("node", path=self.env.get("PATH"))
        tsx_cli = (
            REPO_ROOT / "vendor" / "card_services" / "node_modules" / "tsx" / "dist" / "cli.mjs"
        )
        if not node_bin or not tsx_cli.is_file():
            msg = "Node.js and vendor/card_services tsx are required"
            raise RuntimeError(msg)
        log_path = self.logs_dir / "card-vendor-v2.log"
        fh = log_path.open("w", encoding="utf-8")
        self._log_handles.append(fh)
        child_env = {
            **self.env,
            "PORT": "8411",
            "CARD_AGENT_VERSION": "2",
            "CARD_AGENT_URL": "http://localhost:8401",
            "CARD_STORE_PATH": str(self.card_store_path),
        }
        proc = subprocess.Popen(
            [node_bin, str(tsx_cli), "src/server.ts"],
            cwd=str(REPO_ROOT / "vendor" / "card_services"),
            env=child_env,
            stdout=fh,
            stderr=subprocess.STDOUT,
        )
        self._procs.append(proc)
        self._card_vendor_proc = proc
        wait_http_ok("http://127.0.0.1:8411/health", log_file=log_path)


def repo_python() -> str:
    venv_py = REPO_ROOT / ".venv" / "bin" / "python"
    return str(venv_py) if venv_py.is_file() else sys.executable


def wait_http_ok(url: str, timeout_s: float = 40.0, log_file: Path | None = None) -> None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout_s
    last_err = ""
    while time.monotonic() < deadline:
        try:
            with opener.open(url, timeout=2.0) as resp:
                if 200 <= resp.status < 400:
                    return
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_err = str(exc)
        time.sleep(0.3)
    tail = ""
    if log_file is not None and log_file.is_file():
        lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
        tail = "\n--- log tail ---\n" + "\n".join(lines[-25:])
    msg = f"Timed out waiting for {url}: {last_err}{tail}"
    raise RuntimeError(msg)


def _ensure_ui_built(npm_bin: str, env: dict[str, str], rebuild_ui: bool) -> None:
    next_dir = REPO_ROOT / "ui" / ".next"
    build_id = next_dir / "BUILD_ID"
    if rebuild_ui or not build_id.is_file():
        subprocess.run(
            [npm_bin, "run", "build"],
            cwd=str(REPO_ROOT / "ui"),
            env=env,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )


def _ensure_go_mail_hold_built(env: dict[str, str]) -> Path:
    go_dir = REPO_ROOT / "regen" / "mail_hold_go"
    bin_path = go_dir / "mail_hold_go"
    if not bin_path.is_file():
        go_bin = shutil.which("go")
        if not go_bin:
            msg = "Go toolchain not found on PATH for --mail-hold-impl go"
            raise RuntimeError(msg)
        subprocess.run(
            [go_bin, "build", "-o", "mail_hold_go", "."],
            cwd=str(go_dir),
            env=env,
            check=True,
        )
    return bin_path


@contextmanager
def launch_full_stack(
    *,
    work_dir: Path,
    mail_hold_impl: str = "python",
    model_upstream: str = "scripted/fs-default",
    rebuild_ui: bool = False,
) -> Iterator[RunningStack]:
    """Boot all 15 Springfield Savings services with ephemeral SQLite DBs & Ed25519 keys."""
    py_bin = repo_python()
    local_bin = str(Path.home() / ".local" / "bin")
    path_val = os.environ.get("PATH", "")
    if local_bin not in path_val.split(os.pathsep):
        path_val = f"{local_bin}{os.pathsep}{path_val}"
    node_bin = shutil.which("node", path=path_val)
    npm_bin = shutil.which("npm", path=path_val)
    tsx_cli = REPO_ROOT / "vendor" / "card_services" / "node_modules" / "tsx" / "dist" / "cli.mjs"
    if not node_bin or not npm_bin or not tsx_cli.is_file():
        msg = "Node.js, npm, and vendor/card_services/node_modules are required"
        raise RuntimeError(msg)

    work_dir.mkdir(parents=True, exist_ok=True)
    secrets_dir = work_dir / "secrets"
    logs_dir = work_dir / "logs"
    db_dir = work_dir / "db"
    logs_dir.mkdir(parents=True, exist_ok=True)
    db_dir.mkdir(parents=True, exist_ok=True)
    anchor_path = work_dir / "anchors.log"
    card_store_path = work_dir / "cards.json"
    wire_capture_path = work_dir / "vendor_wire_capture.jsonl"
    wire_capture_path.write_text("", encoding="utf-8")

    base_env = {
        k: v
        for k, v in os.environ.items()
        if k.lower() not in {"http_proxy", "https_proxy", "all_proxy"}
    }
    env: dict[str, str] = {
        **base_env,
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
        "PATH": path_val,
        "PYTHONDONTWRITEBYTECODE": "1",
        "FS_SECRETS_DIR": str(secrets_dir),
        "FS_LOGS_DIR": str(logs_dir),
        "FS_ANCHOR_LOG": str(anchor_path),
        "FS_ANCHOR_PATH": str(anchor_path),
        "FS_RECORDS_URL": "http://127.0.0.1:8010",
        "FS_CONTROL_PLANE_URL": "http://127.0.0.1:8000",
        "FS_CORE_URL": "http://127.0.0.1:8020",
        "FS_EGRESS_URL": "http://127.0.0.1:8030",
        "FS_ORCHESTRATOR_URL": "http://127.0.0.1:8100",
        "FS_CHANNEL_URL": "http://127.0.0.1:8300",
        "FS_CARD_VENDOR_URL": "http://127.0.0.1:8401",
        "FS_PHONE_SIMULATOR_URL": "http://127.0.0.1:8402",
        "FS_MODEL_GATEWAY_URL": "http://127.0.0.1:4000/v1",
        "FS_MODEL": "fs-default",
        "FS_MODEL_UPSTREAM": model_upstream,
        "FS_MODEL_LOCATION": os.environ.get(
            "FS_MODEL_LOCATION",
            "global"
            if ("gemini-3" in model_upstream or "gemini-4" in model_upstream)
            else "us-central1",
        ),
        "LITELLM_LOCAL_MODEL_COST_MAP": "True",
        "NO_DOCS": "True",
        "NO_OPENAPI": "True",
        "LITELLM_MASTER_KEY": f"sk-{secrets.token_hex(24)}",
        "FS_RECORDS_DB_URL": f"sqlite+aiosqlite:///{db_dir / 'records.db'}",
        "FS_CONTROL_PLANE_DB_URL": f"sqlite+aiosqlite:///{db_dir / 'control_plane.db'}",
        "FS_CORE_DB_URL": f"sqlite+aiosqlite:///{db_dir / 'core.db'}",
        "FS_CHANNEL_DB_URL": f"sqlite+aiosqlite:///{db_dir / 'channel.db'}",
        "FS_EGRESS_DB_URL": f"sqlite+aiosqlite:///{db_dir / 'egress.db'}",
        "CARD_STORE_PATH": str(card_store_path),
        "OTEL_EXPORTER": "none",
        "NEXT_PUBLIC_PHONE_SIM_URL": "http://localhost:8402",
        "SESSION_SECRET": secrets.token_hex(32),
    }

    subprocess.run(
        [py_bin, "-B", "-m", "scripts.gen_keys", "--output-dir", str(secrets_dir)],
        cwd=str(REPO_ROOT),
        env=env,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    _ensure_ui_built(npm_bin, env, rebuild_ui)

    procs: list[subprocess.Popen[bytes]] = []
    log_handles: list[Any] = []

    def _spawn(
        name: str,
        cmd: list[str],
        *,
        cwd: Path = REPO_ROOT,
        extra_env: dict[str, str] | None = None,
    ) -> tuple[subprocess.Popen[bytes], Path]:
        log_path = logs_dir / f"{name}.log"
        fh = log_path.open("w", encoding="utf-8")
        log_handles.append(fh)
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env={**env, **(extra_env or {})},
            stdout=fh,
            stderr=subprocess.STDOUT,
        )
        procs.append(proc)
        return proc, log_path

    try:
        _, l_rec = _spawn(
            "records",
            [py_bin, "-B", "-m", "bank.records.server"],
            extra_env={"PORT": "8010"},
        )
        wait_http_ok("http://127.0.0.1:8010/health", log_file=l_rec)

        _, l_cp = _spawn(
            "control-plane",
            [py_bin, "-B", "-m", "bank.control_plane.server"],
            extra_env={"PORT": "8000"},
        )
        wait_http_ok("http://127.0.0.1:8000/health", log_file=l_cp)

        _, l_core = _spawn(
            "core",
            [py_bin, "-B", "-m", "bank.core.server"],
            extra_env={"PORT": "8020"},
        )
        wait_http_ok("http://127.0.0.1:8020/health", log_file=l_core)

        litellm_bin = str(REPO_ROOT / ".venv" / "bin" / "litellm")
        mg_cfg = str(REPO_ROOT / "model_gateway" / "config.yaml")
        if model_upstream.startswith("vertex_ai/"):
            ephemeral_cfg = work_dir / "litellm_live_config.yaml"
            raw_cfg = (REPO_ROOT / "model_gateway" / "config.yaml").read_text(encoding="utf-8")
            # Bound thinking latency on live Gemini 3/4 models without mutating repo config.yaml.
            patched_cfg = raw_cfg.replace(
                "vertex_location: os.environ/FS_MODEL_LOCATION",
                "vertex_location: os.environ/FS_MODEL_LOCATION\n      reasoning_effort: low",
            )
            ephemeral_cfg.write_text(patched_cfg, encoding="utf-8")
            mg_cfg = str(ephemeral_cfg)
        _, l_mg = _spawn(
            "model-gateway",
            [litellm_bin, "--config", mg_cfg, "--port", "4000"],
            extra_env={"PORT": "4000"},
        )
        wait_http_ok("http://127.0.0.1:4000/health/liveliness", log_file=l_mg)

        cv_proc, l_cv = _spawn(
            "card-vendor",
            [node_bin, str(tsx_cli), "src/server.ts"],
            cwd=REPO_ROOT / "vendor" / "card_services",
            extra_env={
                "PORT": "8411",
                "CARD_AGENT_VERSION": "1",
                "CARD_AGENT_URL": "http://localhost:8401",
            },
        )
        wait_http_ok("http://127.0.0.1:8411/health", log_file=l_cv)

        _, l_tap = _spawn(
            "wire-tap",
            [
                py_bin,
                "-B",
                "-m",
                "sim_users.wire_tap",
                "--port",
                "8401",
                "--upstream",
                "http://127.0.0.1:8411",
                "--capture-file",
                str(wire_capture_path),
            ],
        )
        wait_http_ok("http://127.0.0.1:8401/health", log_file=l_tap)

        _, l_ph = _spawn(
            "phone-simulator",
            [py_bin, "-B", "-m", "vendor.phone_simulator.server"],
            extra_env={"PORT": "8402"},
        )
        wait_http_ok("http://127.0.0.1:8402/health", log_file=l_ph)

        subprocess.run(
            [
                py_bin,
                "-B",
                "-m",
                "scripts.register_agents",
                "--control-plane-url",
                "http://127.0.0.1:8000",
                "--apply-baseline",
                "--vendor-url",
                "http://127.0.0.1:8401",
            ],
            cwd=str(REPO_ROOT),
            env=env,
            check=True,
            stdout=subprocess.DEVNULL,
        )

        _, l_addr = _spawn(
            "address-change",
            [py_bin, "-B", "-m", "specialists.address_change.server"],
            extra_env={"PORT": "8201"},
        )
        if mail_hold_impl == "go":
            go_bin = _ensure_go_mail_hold_built(env)
            _, l_mail = _spawn(
                "mail-hold-go",
                [str(go_bin)],
                extra_env={"PORT": "8202", "AGENT_URL": "http://localhost:8202"},
            )
        else:
            _, l_mail = _spawn(
                "mail-hold",
                [py_bin, "-B", "-m", "specialists.mail_hold.server"],
                extra_env={"PORT": "8202"},
            )
        _, l_open = _spawn(
            "open-account",
            [py_bin, "-B", "-m", "specialists.open_account.server"],
            extra_env={"PORT": "8203"},
        )
        _, l_close = _spawn(
            "close-account",
            [py_bin, "-B", "-m", "specialists.close_account.server"],
            extra_env={"PORT": "8204"},
        )
        _, l_egr = _spawn(
            "egress",
            [py_bin, "-B", "-m", "bank.egress.server"],
            extra_env={"PORT": "8030"},
        )

        wait_http_ok("http://127.0.0.1:8201/health", log_file=l_addr)
        wait_http_ok("http://127.0.0.1:8202/health", log_file=l_mail)
        wait_http_ok("http://127.0.0.1:8203/health", log_file=l_open)
        wait_http_ok("http://127.0.0.1:8204/health", log_file=l_close)
        wait_http_ok("http://127.0.0.1:8030/health", log_file=l_egr)

        _, l_orch = _spawn(
            "orchestrator",
            [py_bin, "-B", "-m", "bank.orchestrator.server"],
            extra_env={"PORT": "8100"},
        )
        wait_http_ok("http://127.0.0.1:8100/health", log_file=l_orch)

        _, l_chan = _spawn(
            "channel",
            [py_bin, "-B", "-m", "bank.channel.server"],
            extra_env={"PORT": "8300"},
        )
        wait_http_ok("http://127.0.0.1:8300/health", log_file=l_chan)

        _, l_ui = _spawn(
            "ui",
            [npm_bin, "run", "start", "--", "-p", "3000"],
            cwd=REPO_ROOT / "ui",
        )
        wait_http_ok("http://127.0.0.1:3000/login", log_file=l_ui)

        yield RunningStack(
            tmp_dir=work_dir,
            secrets_dir=secrets_dir,
            logs_dir=logs_dir,
            wire_capture_path=wire_capture_path,
            card_store_path=card_store_path,
            anchor_path=anchor_path,
            env=env,
            repo_py=py_bin,
            mail_hold_impl=mail_hold_impl,
            _procs=procs,
            _log_handles=log_handles,
            _card_vendor_proc=cv_proc,
        )
    finally:
        for proc in reversed(procs):
            if proc.poll() is None:
                proc.terminate()
        for proc in reversed(procs):
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()
        for fh in log_handles:
            fh.close()
