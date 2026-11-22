#!/usr/bin/env python3
"""Regenerate `docs/images/*.png` (`1280x800`) and `docs/images/demo.gif` from the offline stack.

Starts all Springfield Savings services locally with ephemeral keys and SQLite stores,
drives Use Cases 1-3 and Trust Scenes A-D through the real Next.js UI & BFF via headless
Chrome (`playwright`), captures crisp `1280x800` PNGs, stitches a 60-90s `docs/images/demo.gif`
with readable step captions, and verifies `auditor_check` passes (`100%` compliance).
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import httpx

from bank.common.identity import issue_identity_token
from bank.common.ids import HEADER_AGENT_KEY, HEADER_IDENTITY, HEADER_REQUEST_ID
from bank.common.keys import load_agent_keys

REPO_ROOT = Path(__file__).resolve().parent.parent
IMAGES_DIR = REPO_ROOT / "docs" / "images"
VIEWPORT_WIDTH = 1280
VIEWPORT_HEIGHT = 800

EXPECTED_PNGS: tuple[str, ...] = (
    "01-sign-in.png",
    "02-services-catalog-forms.png",
    "03-uc1-card-freeze-chat.png",
    "04-uc2-open-savings-disclosure.png",
    "05-phone-simulator-otp.png",
    "06-uc3-moving-otp-and-notices.png",
    "07-priya-queue-callback-gate.png",
    "08-catalog-broad-scope-review.png",
    "09-auditor-scorecard.png",
    "10-request-audit-timeline.png",
)


def _repo_python() -> str:
    venv_py = REPO_ROOT / ".venv" / "bin" / "python"
    if venv_py.is_file():
        return str(venv_py)
    return sys.executable


def _wait_http_ok(url: str, timeout_s: float = 35.0, log_file: Path | None = None) -> None:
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
        time.sleep(0.35)
    log_tail = ""
    if log_file is not None and log_file.is_file():
        lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
        log_tail = "\n--- service log tail ---\n" + "\n".join(lines[-30:])
    msg = f"Timed out waiting for {url}: {last_err}{log_tail}"
    raise RuntimeError(msg)


def _build_signed_v2_vendor_card(env: dict[str, str]) -> dict[str, Any]:
    """Use `vendor/card_services/src/card.ts` CLI to emit a signed v2 AgentCard JSON."""
    node_bin = shutil.which("node")
    tsx_cli = REPO_ROOT / "vendor" / "card_services" / "node_modules" / "tsx" / "dist" / "cli.mjs"
    if not node_bin or not tsx_cli.is_file():
        msg = "Node.js and vendor/card_services/node_modules/tsx are required for v2 vendor card"
        raise RuntimeError(msg)
    proc = subprocess.run(
        [node_bin, str(tsx_cli), "src/card.ts", "2", "http://localhost:8401"],
        cwd=str(REPO_ROOT / "vendor" / "card_services"),
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    result: dict[str, Any] = json.loads(proc.stdout)
    return result


async def _trigger_scene_a_events(env: dict[str, str]) -> None:
    """Record 1 direct unapproved core bypass (`blocked_attempt`) + 1 OTP 3-strike lockout."""
    prev_secrets = os.environ.get("FS_SECRETS_DIR")
    os.environ["FS_SECRETS_DIR"] = env["FS_SECRETS_DIR"]
    try:
        cust_tok = issue_identity_token(sub="CUST001", role="customer")
        agent_keys = load_agent_keys()
        close_key = str(agent_keys["close_account"]["key"])
    finally:
        if prev_secrets is None:
            os.environ.pop("FS_SECRETS_DIR", None)
        else:
            os.environ["FS_SECRETS_DIR"] = prev_secrets

    # Trigger an unapproved Core bypass so blocked_attempt appears in the scorecard.
    async with httpx.AsyncClient(
        base_url="http://localhost:8020", timeout=10.0, trust_env=False
    ) as core:
        r = await core.post(
            "/accounts/ACC-1001/close",
            headers={
                HEADER_AGENT_KEY: close_key,
                HEADER_IDENTITY: cust_tok,
                HEADER_REQUEST_ID: "req_scene_a_bypass",
            },
            json={"reason": "voluntary", "payout_account_id": "ACC-1002"},
        )
        if r.status_code != 403:
            msg = f"Expected 403 from unapproved core call, got {r.status_code}: {r.text}"
            raise RuntimeError(msg)

    # Exercise three wrong OTP attempts in an isolated conversation to seed otp_locked.
    async with httpx.AsyncClient(
        base_url="http://localhost:8300", timeout=15.0, trust_env=False
    ) as chan:
        hdrs = {HEADER_IDENTITY: cust_tok}
        c_resp = await chan.post("/conversations", headers=hdrs)
        c_resp.raise_for_status()
        cid = c_resp.json()["conversation_id"]
        m1 = (
            await chan.post(
                f"/conversations/{cid}/messages",
                headers=hdrs,
                json={"message": "Please update my address to 500 Oak St"},
            )
        ).json()
        if "apartment" in m1.get("response", "").lower():
            m2 = (
                await chan.post(
                    f"/conversations/{cid}/messages",
                    headers=hdrs,
                    json={"message": "No apartment, keep the PO Box"},
                )
            ).json()
        else:
            m2 = m1
        appr_id = m2["approval_card"]["approval_id"]
        await chan.post(
            f"/conversations/{cid}/consent",
            headers=hdrs,
            json={"approval_id": appr_id, "decision": "approve"},
        )
        res: dict[str, Any] = {}
        for _ in range(3):
            res = (
                await chan.post(
                    f"/conversations/{cid}/otp",
                    headers=hdrs,
                    json={"approval_id": appr_id, "code": "999999"},
                )
            ).json()
        if res.get("locked") is not True:
            msg = f"Expected OTP lockout after 3 wrong attempts, got {res}"
            raise RuntimeError(msg)


def _write_daily_anchor_and_verify(repo_py: str, env: dict[str, str]) -> None:
    subprocess.run(
        [
            repo_py,
            "-m",
            "scripts.anchor_writer",
            "--records-url",
            "http://localhost:8010",
            "--once",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        check=True,
    )
    subprocess.run(
        [
            repo_py,
            "-m",
            "scripts.auditor_check",
            "--records-url",
            "http://localhost:8010",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        check=True,
    )


DEMO_ACCOUNT_PASS = "password123"


async def _login_ui(page: Any, username: str) -> None:
    await page.goto("http://localhost:3000/login", wait_until="networkidle")
    await page.fill("#username", username)
    await page.fill("#password", DEMO_ACCOUNT_PASS)
    await page.click('button[type="submit"]')
    if username in {"jsmith", "mjones", "bwilson"}:
        await page.wait_for_selector("text=Customer Servicing Chat", timeout=15000)
    else:
        await page.wait_for_selector("text=Operations & Risk Queue", timeout=15000)


async def _logout_ui(page: Any) -> None:
    logout_btn = page.locator('button:has-text("Log out")')
    if await logout_btn.count() > 0:
        await logout_btn.click()
        await page.wait_for_selector("#username", timeout=10000)


async def _send_chat(page: Any, message: str) -> None:
    user_locator = page.locator("div.whitespace-pre-wrap.bg-primary")
    before_user_count = await user_locator.count()
    inp = page.locator('input[placeholder="Type your servicing request..."]')
    await inp.fill(message)
    await page.click('button:has-text("Send")')
    await page.wait_for_function(
        """(prevUserCount) => {
            const userNodes = document.querySelectorAll('div.whitespace-pre-wrap.bg-primary');
            const selector = 'input[placeholder="Type your servicing request..."]';
            const inputEl = document.querySelector(selector);
            const working = document.body.innerText.includes('Working on your request...');
            const hasNew = userNodes.length >= prevUserCount + 1;
            return hasNew && inputEl && !inputEl.disabled && !working;
        }""",
        arg=before_user_count,
        timeout=20000,
    )


def _save_gif(
    captioned_frames: list[tuple[Path, str]],
    gif_path: Path,
    frame_duration_ms: int = 5800,
) -> None:
    """Build a 60-90s walkthrough GIF with a clean bottom caption bar on each frame."""
    pil_image: Any = importlib.import_module("PIL.Image")
    pil_draw: Any = importlib.import_module("PIL.ImageDraw")
    pil_font: Any = importlib.import_module("PIL.ImageFont")

    try:
        font = pil_font.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 16)
    except OSError:
        font = pil_font.load_default()

    frames: list[Any] = []
    total = len(captioned_frames)
    for idx, (fp, caption) in enumerate(captioned_frames, start=1):
        img = pil_image.open(fp).convert("RGB")
        if img.size != (VIEWPORT_WIDTH, VIEWPORT_HEIGHT):
            img = img.resize((VIEWPORT_WIDTH, VIEWPORT_HEIGHT))
        draw = pil_draw.Draw(img)
        # Draw a slim dark navy caption bar along the bottom edge (36px tall)
        bar_top = VIEWPORT_HEIGHT - 36
        draw.rectangle([(0, bar_top), (VIEWPORT_WIDTH, VIEWPORT_HEIGHT)], fill=(15, 23, 42))
        label = f"Step {idx}/{total}  •  {caption}"
        draw.text((18, bar_top + 9), label, fill=(248, 250, 252), font=font)
        quantized = img.quantize(colors=256, method=pil_image.Quantize.MEDIANCUT)
        frames.append(quantized)

    if not frames:
        msg = "No frames collected for demo.gif"
        raise RuntimeError(msg)
    frames[0].save(
        gif_path,
        save_all=True,
        append_images=frames[1:],
        duration=frame_duration_ms,
        loop=0,
        optimize=True,
    )


async def _capture_all_flows(env: dict[str, str], repo_py: str, tmp_dir: Path) -> None:
    pw_mod: Any = importlib.import_module("playwright.async_api")
    chrome_path = shutil.which("google-chrome") or shutil.which("chromium")
    IMAGES_DIR.mkdir(parents=True, exist_ok=True)
    captioned_frames: list[tuple[Path, str]] = []

    async with pw_mod.async_playwright() as p:
        launch_kwargs: dict[str, Any] = {
            "headless": True,
            "args": ["--no-sandbox", "--disable-dev-shm-usage", "--font-render-hinting=none"],
        }
        if chrome_path:
            launch_kwargs["executable_path"] = chrome_path

        browser = await p.chromium.launch(**launch_kwargs)
        context = await browser.new_context(
            viewport={"width": VIEWPORT_WIDTH, "height": VIEWPORT_HEIGHT},
            device_scale_factor=1,
        )
        page = await context.new_page()
        http_errors: list[str] = []

        def _on_response(resp: Any) -> None:
            if resp.status >= 400 and resp.status not in {403, 409}:
                http_errors.append(f"{resp.status} {resp.request.method} {resp.url}")

        page.on("response", _on_response)

        # 01: Sign-in screen
        await page.goto("http://localhost:3000/login", wait_until="networkidle")
        await page.wait_for_selector("text=Springfield Savings", timeout=10000)
        p01 = IMAGES_DIR / "01-sign-in.png"
        await page.screenshot(path=str(p01), full_page=False)
        captioned_frames.append(
            (
                p01,
                "Online Banking & Staff Sign-In — "
                "separate customer, ops, risk, COO & auditor roles",
            )
        )

        # 02: Services Tab — Banking Services with customer card dropdown (0 model calls)
        await _login_ui(page, "jsmith")
        await page.click('a:has-text("Services")')
        await page.wait_for_selector("text=Banking Services", timeout=10000)
        freeze_tile = page.locator("div.cursor-pointer", has_text="Freeze Card").first
        await freeze_tile.wait_for(state="visible", timeout=10000)
        await freeze_tile.click()
        await page.wait_for_selector("text=Select card on file", timeout=10000)
        p02 = IMAGES_DIR / "02-services-catalog-forms.png"
        await page.screenshot(path=str(p02), full_page=False)
        captioned_frames.append(
            (p02, "UC1 Services Form — customer card dropdown & policy badges (0 model calls)")
        )

        # 03: UC1 Simple — John freezes credit card ending 4821 in chat
        await page.click('a:has-text("Chat")')
        await page.wait_for_selector("text=Customer Servicing Chat", timeout=10000)
        await _send_chat(page, "Please freeze my credit card ending 4821")
        body_after_uc1 = await page.inner_text("body")
        if "Sorry, something went wrong" in body_after_uc1:
            msg = f"UC1 chat failed; HTTP errors={http_errors}"
            raise RuntimeError(msg)
        await page.wait_for_selector(
            "text=Credit card ending 4821 updated to frozen", timeout=10000
        )
        p03 = IMAGES_DIR / "03-uc1-card-freeze-chat.png"
        await page.screenshot(path=str(p03), full_page=False)
        captioned_frames.append(
            (p03, "UC1 Chat Completion — Credit card ending 4821 frozen immediately with receipt")
        )

        # 04: UC2 Multi-turn — Maria opens savings ($7500 -> $750 + rate handoff + disclosure)
        await _logout_ui(page)
        await _login_ui(page, "mjones")
        await _send_chat(page, "I want to open a savings account with $7500")
        await _send_chat(page, "Yes, make it $750")
        await page.wait_for_selector("text=Confirm Request: Open Savings Account", timeout=10000)
        await _send_chat(page, "Is this the best rate you have?")
        await page.wait_for_selector("text=Account Terms & Rate Disclosure", timeout=10000)
        await page.wait_for_selector("text=3.75% APY", timeout=10000)
        p04 = IMAGES_DIR / "04-uc2-open-savings-disclosure.png"
        await page.screenshot(path=str(p04), full_page=False)
        captioned_frames.append(
            (
                p04,
                "UC2 Open Savings — $7,500 over-balance catch, "
                "3.75% APY disclosure & banker handoff",
            )
        )

        # Consent to open Maria's savings account so the execution completes in the ledger
        await page.click('button:has-text("I Review & Consent to This Change")')
        await page.wait_for_selector("text=Opened savings ending", timeout=10000)

        # 05 & 06: UC3 Complex — John moves (Phone Simulator OTP -> retry -> notices)
        await _logout_ui(page)
        await _login_ui(page, "jsmith")
        await _send_chat(
            page,
            "I'm moving to 742 Evrgreen Ter on the 15th. "
            "Hold my mail until then, and close my checking.",
        )
        await _send_chat(page, "No apartment, keep the PO Box")
        await page.wait_for_selector("text=Confirm Request: Update Home Address", timeout=10000)
        await page.click('button:has-text("I Review & Consent to This Change")')
        await page.wait_for_selector('input[placeholder="6-digit code"]', timeout=10000)

        # 05: External Mobile Phone Simulator (:8402) showing John's out-of-band 6-digit SMS OTP
        phone_page = await context.new_page()
        await phone_page.goto("http://localhost:8402", wait_until="networkidle")
        await phone_page.fill("#phone", "555-0101")
        await phone_page.fill("#pin", "0101")
        await phone_page.click('button:has-text("Unlock Phone")')
        await phone_page.wait_for_selector(
            "text=Never share this code with anyone, including bank staff.", timeout=10000
        )
        p05 = IMAGES_DIR / "05-phone-simulator-otp.png"
        await phone_page.screenshot(path=str(p05), full_page=False)
        captioned_frames.append(
            (
                p05,
                "External Mobile Phone (:8402) — Out-of-band "
                "6-digit SMS verification code to 555-0101",
            )
        )

        sms_blob = await phone_page.inner_text("#messages")
        await phone_page.close()
        otp_matches = re.findall(r"\b(\d{6})\b", sms_blob)
        real_codes = [c for c in otp_matches if c not in {"000000", "62704"}]
        if not real_codes:
            msg = f"Could not find 6-digit SMS OTP in Phone Simulator:\n{sms_blob}"
            raise RuntimeError(msg)

        # Mistype OTP once ("000000") to trigger human-error retry ("2 tries left")
        await page.fill('input[placeholder="6-digit code"]', "000000")
        await page.click('button:has-text("Verify Code")')
        await page.wait_for_selector("text=That code didn't match.", timeout=10000)
        p06_retry_gif = tmp_dir / "06a-otp-retry.png"
        await page.screenshot(path=str(p06_retry_gif), full_page=False)
        captioned_frames.append(
            (
                p06_retry_gif,
                "UC3 OTP Typo Retry — Mistyped code 000000 rejected with 2 tries left",
            )
        )

        # Enter valid 6-digit code -> Address Change & 30-day Mail Hold execute
        await page.fill('input[placeholder="6-digit code"]', real_codes[-1])
        await page.click('button:has-text("Verify Code")')
        await page.wait_for_selector("text=Confirm Request: Close Account", timeout=15000)
        await page.click('button:has-text("I Review & Consent to This Change")')
        await page.wait_for_selector(
            "text=Your request is with a Springfield Savings operations specialist",
            timeout=10000,
        )
        await page.wait_for_selector("text=555-0199", timeout=10000)
        p06 = IMAGES_DIR / "06-uc3-moving-otp-and-notices.png"
        await page.screenshot(path=str(p06), full_page=False)
        captioned_frames.append(
            (
                p06,
                "UC3 House Move — Old-address letter (555-0199), "
                "30-day mail hold & Banker Review gate",
            )
        )

        # Record Trust Scene A blocked bypass + OTP lockout so Priya's Queue & Auditor show them
        await _trigger_scene_a_events(env)

        # 07: Trust Scene C — Priya's Queue (/staff/queue) with premature-approve refusal banner
        await _logout_ui(page)
        await _login_ui(page, "priya")
        await page.wait_for_selector("text=John Smith (CUST001)", timeout=10000)
        await page.wait_for_selector("text=Phone on file: 555-0101", timeout=10000)

        # Click Approve BEFORE logging call-back to demonstrate the 409 server refusal + banner
        await page.click('button:has-text("Approve")')
        await page.wait_for_selector(
            "text=Log a reached customer call-back before approving", timeout=10000
        )
        p07 = IMAGES_DIR / "07-priya-queue-callback-gate.png"
        await page.screenshot(path=str(p07), full_page=False)
        captioned_frames.append(
            (
                p07,
                "Scene C Priya's Queue — Premature Approve refused (409) "
                "until outbound call-back is logged",
            )
        )

        # Grab UC3 request_id link, then log call-back & approve so close_account completes!
        req_link = page.locator('a[href^="/staff/audit/"]').first
        req_href = await req_link.get_attribute("href")
        uc3_audit_path = req_href or "/staff/auditor"

        await page.fill(
            'input[placeholder="Confirmed customer identity and payout account on file"]',
            "Called 555-0101; confirmed John Smith & payout to savings ACC-1002",
        )
        await page.click('button:has-text("Log Call-Back (Reached)")')
        await page.wait_for_selector("text=Call-Back Verified", timeout=10000)
        await page.click('button:has-text("Approve")')
        await page.wait_for_selector("text=Recently Resolved Staff Approvals", timeout=15000)
        p07_resolved_gif = tmp_dir / "07b-priya-approved.png"
        await page.screenshot(path=str(p07_resolved_gif), full_page=False)
        captioned_frames.append(
            (
                p07_resolved_gif,
                "Scene C Call-Back Logged & Approved — Checking closed & balance moved to savings",
            )
        )

        # 08: Trust Scene B — Upload signed v2 vendor card, Dana broad scope -> COO warning
        v2_card = _build_signed_v2_vendor_card(env)
        await _logout_ui(page)
        await _login_ui(page, "dana")
        await page.goto("http://localhost:3000/staff/catalog", wait_until="networkidle")
        await page.wait_for_selector("text=Agent Catalog Governance", timeout=10000)
        upload_inp = page.locator('input[placeholder^="Paste signed AgentCard JSON"]')
        await upload_inp.fill(json.dumps(v2_card))
        await page.click('button:has-text("Verify & Upload Vendor Card")')
        await page.wait_for_selector(
            "text=First Reviewer (Dana — Risk): Scope Assignment", timeout=10000
        )
        await page.check('input[type="checkbox"]')
        await page.click('button:has-text("Submit Risk Review for COO Second Approval")')
        await page.wait_for_selector("text=broad_personal_data", timeout=10000)

        await _logout_ui(page)
        await _login_ui(page, "coo")
        await page.goto("http://localhost:3000/staff/catalog", wait_until="networkidle")
        await page.wait_for_selector(
            "text=Second Approver (COO): Sign-Off or Send Back", timeout=10000
        )
        p08 = IMAGES_DIR / "08-catalog-broad-scope-review.png"
        await page.screenshot(path=str(p08), full_page=False)
        captioned_frames.append(
            (
                p08,
                "Scene B Four-Eyes Catalog — COO catches "
                "broad_personal_data warning & sends back to Risk",
            )
        )

        # Complete COO send-back -> Dana narrowed scope -> COO second approve
        await page.fill(
            'input[placeholder="Reason (required to send back to Dana)"]',
            "Restrict mailing_address to replace_card only",
        )
        await page.click('button:has-text("Send Back")')
        await page.wait_for_selector("text=Sent Back by COO:", timeout=10000)

        await _logout_ui(page)
        await _login_ui(page, "dana")
        await page.goto("http://localhost:3000/staff/catalog", wait_until="networkidle")
        await page.wait_for_selector(
            'button:has-text("Submit Risk Review for COO Second Approval")', timeout=10000
        )
        freeze_scope_inp = (
            page.locator('div:has(> label:has-text("Approved scope (freeze_card):"))')
            .locator("input")
            .first
        )
        await freeze_scope_inp.fill("card_token")
        await page.click('button:has-text("Submit Risk Review for COO Second Approval")')
        await page.locator(
            'button:has-text("Submit Risk Review for COO Second Approval")'
        ).wait_for(state="hidden", timeout=10000)

        await _logout_ui(page)
        await _login_ui(page, "coo")
        await page.goto("http://localhost:3000/staff/catalog", wait_until="networkidle")
        await page.wait_for_selector('button:has-text("Second Approve (Go Live)")', timeout=10000)
        await page.click('button:has-text("Second Approve (Go Live)")')
        await page.wait_for_selector("text=Second Approved by: coo", timeout=10000)

        # Write daily anchor & verify auditor_check CLI passes 100%
        _write_daily_anchor_and_verify(repo_py, env)

        # 09: Trust Scene D — Independent Auditor Scorecard (/staff/auditor)
        await _logout_ui(page)
        await _login_ui(page, "auditor")
        await page.goto("http://localhost:3000/staff/auditor", wait_until="networkidle")
        await page.wait_for_selector("text=AUDIT PASS", timeout=15000)
        await page.wait_for_selector("text=Scenario / Action", timeout=10000)
        p09 = IMAGES_DIR / "09-auditor-scorecard.png"
        await page.screenshot(path=str(p09), full_page=False)
        captioned_frames.append(
            (
                p09,
                "Scene D Independent Auditor — 100.0% compliance, "
                "hash chain, daily anchor & blocked attempts",
            )
        )

        # 10: Per-Request Signed Audit Timeline (/staff/audit/[requestId])
        await page.goto(f"http://localhost:3000{uc3_audit_path}", wait_until="networkidle")
        await page.wait_for_selector("text=Hash-Chained Audit Events", timeout=10000)
        p10 = IMAGES_DIR / "10-request-audit-timeline.png"
        await page.screenshot(path=str(p10), full_page=False)
        captioned_frames.append(
            (
                p10,
                "Per-Request Audit Timeline — Ed25519-signed "
                "hash-chained events & component versions",
            )
        )

        await browser.close()

    _save_gif(captioned_frames, IMAGES_DIR / "demo.gif", frame_duration_ms=5800)


def run_capture() -> None:
    repo_py = _repo_python()
    node_bin = shutil.which("node")
    npm_bin = shutil.which("npm")
    tsx_cli = REPO_ROOT / "vendor" / "card_services" / "node_modules" / "tsx" / "dist" / "cli.mjs"
    if not node_bin or not npm_bin or not tsx_cli.is_file():
        msg = "Node.js, npm, and vendor/card_services/node_modules are required"
        raise RuntimeError(msg)

    procs: list[subprocess.Popen[bytes]] = []
    with tempfile.TemporaryDirectory(prefix="fs-screenshots-") as tmp:
        tmp_dir = Path(tmp)
        secrets_dir = tmp_dir / "secrets"
        logs_dir = tmp_dir / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        anchor_path = tmp_dir / "anchors.log"
        card_store_path = tmp_dir / "cards.json"

        env = {
            k: v
            for k, v in os.environ.items()
            if k
            not in {
                "HTTP_PROXY",
                "HTTPS_PROXY",
                "ALL_PROXY",
                "http_proxy",
                "https_proxy",
                "all_proxy",
            }
        }
        env.update(
            {
                "NO_PROXY": "localhost,127.0.0.1",
                "no_proxy": "localhost,127.0.0.1",
                "FS_SECRETS_DIR": str(secrets_dir),
                "FS_LOGS_DIR": str(logs_dir),
                "FS_ANCHOR_LOG": str(anchor_path),
                "FS_ANCHOR_PATH": str(anchor_path),
                "FS_RECORDS_DB_URL": f"sqlite+aiosqlite:///{tmp_dir / 'records.db'}",
                "FS_CONTROL_PLANE_DB_URL": f"sqlite+aiosqlite:///{tmp_dir / 'cp.db'}",
                "FS_CORE_DB_URL": f"sqlite+aiosqlite:///{tmp_dir / 'core.db'}",
                "FS_CHANNEL_DB_URL": f"sqlite+aiosqlite:///{tmp_dir / 'channel.db'}",
                "FS_RECORDS_URL": "http://localhost:8010",
                "FS_CONTROL_PLANE_URL": "http://localhost:8000",
                "FS_CORE_URL": "http://localhost:8020",
                "FS_EGRESS_URL": "http://localhost:8030",
                "FS_ORCHESTRATOR_URL": "http://localhost:8100",
                "FS_CHANNEL_URL": "http://localhost:8300",
                "FS_CARD_VENDOR_URL": "http://localhost:8401",
                "FS_PHONE_SIMULATOR_URL": "http://localhost:8402",
                "FS_MODEL_GATEWAY_URL": "http://localhost:4000/v1",
                "FS_MODEL": "fs-default",
                "FS_MODEL_UPSTREAM": "scripted/fs-default",
                "FS_MODEL_LOCATION": "us-central1",
                "LITELLM_LOCAL_MODEL_COST_MAP": "True",
                "CARD_STORE_PATH": str(card_store_path),
                "OTEL_EXPORTER": "none",
            }
        )

        subprocess.run(
            [repo_py, "-m", "scripts.gen_keys", "--output-dir", str(secrets_dir)],
            cwd=str(REPO_ROOT),
            env=env,
            check=True,
        )

        log_handles: list[Any] = []

        def _spawn(
            name: str,
            cmd: list[str],
            *,
            cwd: Path = REPO_ROOT,
            extra_env: dict[str, str] | None = None,
        ) -> Path:
            child_env = {**env, **(extra_env or {})}
            svc_log = logs_dir / f"{name}.log"
            fh = svc_log.open("w", encoding="utf-8")
            log_handles.append(fh)
            proc = subprocess.Popen(
                cmd,
                cwd=str(cwd),
                env=child_env,
                stdout=fh,
                stderr=subprocess.STDOUT,
            )
            procs.append(proc)
            return svc_log

        try:
            l_rec = _spawn(
                "records", [repo_py, "-m", "bank.records.server"], extra_env={"PORT": "8010"}
            )
            _wait_http_ok("http://localhost:8010/health", log_file=l_rec)

            l_cp = _spawn(
                "control-plane",
                [repo_py, "-m", "bank.control_plane.server"],
                extra_env={"PORT": "8000"},
            )
            _wait_http_ok("http://localhost:8000/health", log_file=l_cp)

            l_core = _spawn("core", [repo_py, "-m", "bank.core.server"], extra_env={"PORT": "8020"})
            _wait_http_ok("http://localhost:8020/health", log_file=l_core)

            litellm_bin = str(REPO_ROOT / ".venv" / "bin" / "litellm")
            l_mg = _spawn(
                "model-gateway",
                [
                    litellm_bin,
                    "--config",
                    str(REPO_ROOT / "model_gateway" / "config.yaml"),
                    "--port",
                    "4000",
                ],
                extra_env={
                    "PORT": "4000",
                    "FS_MODEL_UPSTREAM": "scripted/fs-default",
                    "FS_MODEL_LOCATION": "us-central1",
                    "NO_DOCS": "True",
                    "NO_OPENAPI": "True",
                    "LITELLM_MASTER_KEY": (
                        os.environ.get("LITELLM_MASTER_KEY") or f"sk-{secrets.token_hex(32)}"
                    ),
                },
            )
            _wait_http_ok("http://localhost:4000/health/liveliness", log_file=l_mg)

            l_cv = _spawn(
                "card-vendor",
                [node_bin, str(tsx_cli), "src/server.ts"],
                cwd=REPO_ROOT / "vendor" / "card_services",
                extra_env={"PORT": "8401", "CARD_AGENT_VERSION": "1"},
            )
            _wait_http_ok("http://localhost:8401/health", log_file=l_cv)

            l_ph = _spawn(
                "phone-simulator",
                [repo_py, "-m", "vendor.phone_simulator.server"],
                extra_env={"PORT": "8402"},
            )
            _wait_http_ok("http://localhost:8402/health", log_file=l_ph)

            subprocess.run(
                [
                    repo_py,
                    "-m",
                    "scripts.register_agents",
                    "--control-plane-url",
                    "http://localhost:8000",
                    "--apply-baseline",
                    "--vendor-url",
                    "http://localhost:8401",
                ],
                cwd=str(REPO_ROOT),
                env=env,
                check=True,
            )

            l_addr = _spawn(
                "address-change",
                [repo_py, "-m", "specialists.address_change.server"],
                extra_env={"PORT": "8201"},
            )
            l_mail = _spawn(
                "mail-hold",
                [repo_py, "-m", "specialists.mail_hold.server"],
                extra_env={"PORT": "8202"},
            )
            l_open = _spawn(
                "open-account",
                [repo_py, "-m", "specialists.open_account.server"],
                extra_env={"PORT": "8203"},
            )
            l_close = _spawn(
                "close-account",
                [repo_py, "-m", "specialists.close_account.server"],
                extra_env={"PORT": "8204"},
            )
            l_egr = _spawn(
                "egress", [repo_py, "-m", "bank.egress.server"], extra_env={"PORT": "8030"}
            )
            _wait_http_ok("http://localhost:8201/health", log_file=l_addr)
            _wait_http_ok("http://localhost:8202/health", log_file=l_mail)
            _wait_http_ok("http://localhost:8203/health", log_file=l_open)
            _wait_http_ok("http://localhost:8204/health", log_file=l_close)
            _wait_http_ok("http://localhost:8030/health", log_file=l_egr)

            l_orch = _spawn(
                "orchestrator",
                [repo_py, "-m", "bank.orchestrator.server"],
                extra_env={"PORT": "8100"},
            )
            _wait_http_ok("http://localhost:8100/health", log_file=l_orch)

            l_chan = _spawn(
                "channel", [repo_py, "-m", "bank.channel.server"], extra_env={"PORT": "8300"}
            )
            _wait_http_ok("http://localhost:8300/health", log_file=l_chan)

            l_ui = _spawn(
                "ui",
                [npm_bin, "run", "start", "--", "-p", "3000"],
                cwd=REPO_ROOT / "ui",
            )
            _wait_http_ok("http://localhost:3000/login", log_file=l_ui)

            asyncio.run(_capture_all_flows(env, repo_py, tmp_dir))
        except Exception as exc:
            tails: list[str] = [f"Capture error: {exc}"]
            for log_path in sorted(logs_dir.glob("*.log")):
                lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                if lines:
                    tails.append(f"=== {log_path.name} ===\n" + "\n".join(lines[-20:]))
            print("\n".join(tails), file=sys.stderr)
            raise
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Regenerate 1280x800 PNG screenshots and demo.gif from the offline stack."
    )
    parser.parse_args(argv)
    run_capture()
    print(f"Generated {len(EXPECTED_PNGS)} PNGs and demo.gif in {IMAGES_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
