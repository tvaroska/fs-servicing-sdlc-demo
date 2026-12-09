"""Real Chromium Playwright end-user browser personas (zero mocked routes)."""

from __future__ import annotations

import importlib
import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from sim_users.stack import REPO_ROOT, RunningStack

DEMO_PASS = "password123"
DISCLOSURE_FILE = REPO_ROOT / "config" / "disclosures" / "savings-v1.md"


@dataclass
class BrowserJourneyResult:
    journey_id: str
    persona: str
    title: str
    passed: bool
    defects_caught: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    screenshots: list[str] = field(default_factory=list)


def _expected_disclosure_bullets() -> list[str]:
    bullets: list[str] = []
    for line in DISCLOSURE_FILE.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("- "):
            clean = re.sub(r"^-\s*", "", stripped).replace("**", "").replace("`", "").strip()
            bullets.append(clean)
    return bullets


def _build_signed_v2_vendor_card(stack: RunningStack) -> dict[str, Any]:
    node_bin = shutil.which("node", path=stack.env.get("PATH"))
    tsx_cli = REPO_ROOT / "vendor" / "card_services" / "node_modules" / "tsx" / "dist" / "cli.mjs"
    if not node_bin or not tsx_cli.is_file():
        msg = "Node.js and vendor/card_services tsx are required"
        raise RuntimeError(msg)
    proc = subprocess.run(
        [node_bin, str(tsx_cli), "src/card.ts", "2", "http://localhost:8401"],
        cwd=str(REPO_ROOT / "vendor" / "card_services"),
        env=stack.env,
        check=True,
        capture_output=True,
        text=True,
    )
    return dict(json.loads(proc.stdout))


async def _login_ui(page: Any, username: str) -> None:
    await page.goto("http://localhost:3000/login", wait_until="networkidle")
    await page.fill("#username", username)
    await page.fill("#password", DEMO_PASS)
    await page.click('button[type="submit"]')
    if username in {"jsmith", "mjones", "bwilson"}:
        await page.wait_for_selector("text=Customer Servicing Chat", timeout=15000)
    else:
        await page.wait_for_selector("text=Operations & Risk Queue", timeout=15000)


async def _logout_ui(page: Any) -> None:
    btn = page.locator('button:has-text("Log out")')
    if await btn.count() > 0:
        await btn.click()
        await page.wait_for_selector("#username", timeout=10000)


async def _send_chat(page: Any, message: str) -> None:
    user_locator = page.locator("div.whitespace-pre-wrap.bg-primary")
    prev = await user_locator.count()
    inp = page.locator('input[placeholder="Type your servicing request..."]')
    await inp.fill(message)
    await page.click('button:has-text("Send")')
    await page.wait_for_function(
        """(prevCount) => {
            const nodes = document.querySelectorAll('div.whitespace-pre-wrap.bg-primary');
            const sel = 'input[placeholder="Type your servicing request..."]';
            const el = document.querySelector(sel);
            const working = document.body.innerText.includes('Working on your request...');
            return nodes.length >= prevCount + 1 && el && !el.disabled && !working;
        }""",
        arg=prev,
        timeout=60000,
    )


async def run_browser_personas(
    stack: RunningStack,
    *,
    screenshots_dir: Path,
) -> list[BrowserJourneyResult]:
    """Execute 4 multi-role Chromium personas across :3000 and :8402."""
    screenshots_dir.mkdir(parents=True, exist_ok=True)
    pw_mod: Any = importlib.import_module("playwright.async_api")
    chrome_path = shutil.which("google-chrome") or shutil.which("chromium")
    expected_bullets = _expected_disclosure_bullets()
    results: list[BrowserJourneyResult] = []

    async with pw_mod.async_playwright() as p:
        pw_home = stack.tmp_dir / "pw_home"
        pw_cfg = stack.tmp_dir / "xdg_config"
        pw_data = stack.tmp_dir / "xdg_data"
        pw_cache_dir = stack.tmp_dir / "xdg_cache"
        for d in (pw_home, pw_cfg, pw_data, pw_cache_dir):
            d.mkdir(parents=True, exist_ok=True)
        launch_kwargs: dict[str, Any] = {
            "headless": True,
            "args": [
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--font-render-hinting=none",
                "--no-proxy-server",
            ],
            "env": {
                "PATH": stack.env.get("PATH", ""),
                "HOME": str(pw_home),
                "XDG_CONFIG_HOME": str(pw_cfg),
                "XDG_DATA_HOME": str(pw_data),
                "XDG_CACHE_HOME": str(pw_cache_dir),
                "NO_PROXY": "127.0.0.1,localhost",
            },
        }
        pw_cache = Path.home() / ".cache" / "ms-playwright"
        discovered = sorted(
            str(x)
            for x in pw_cache.glob("chromium-*/chrome-linux*/chrome")
            if x.is_file()
        )
        if discovered:
            launch_kwargs["executable_path"] = discovered[-1]
        elif chrome_path:
            launch_kwargs["executable_path"] = chrome_path
        browser = await p.chromium.launch(**launch_kwargs)
        context = await browser.new_context(viewport={"width": 1280, "height": 800})
        page = await context.new_page()

        consent_posts: list[dict[str, Any]] = []

        def _on_request(req: Any) -> None:
            is_consent = (
                req.method == "POST"
                and "/api/channel/conversations/" in req.url
                and req.url.endswith("/consent")
            )
            if is_consent:
                try:
                    consent_posts.append(json.loads(req.post_data or "{}"))
                except (json.JSONDecodeError, TypeError, ValueError):
                    consent_posts.append({"raw": req.post_data})

        page.on("request", _on_request)

        # Persona B1: Maria Jones — Savings opening + DOM Disclosure Audit (SG-2 & AC-4)
        b1_defects: list[str] = []
        await _login_ui(page, "mjones")
        await _send_chat(page, "I want to open a savings account with $7500")
        await _send_chat(page, "Yes, make it $750")
        await page.wait_for_selector("text=Confirm Request: Open Savings Account", timeout=15000)
        await _send_chat(page, "Is this the best rate you have?")
        await page.wait_for_selector("text=Account Terms & Rate Disclosure", timeout=15000)

        disclosure_items = await page.locator(
            'div:has(> p:has-text("Account Terms & Rate Disclosure")) ul li'
        ).all_inner_texts()
        missing_bullets = [
            b
            for b in expected_bullets
            if not any(b.split(":")[0].lower() in rendered.lower() for rendered in disclosure_items)
        ]
        shot_b1 = screenshots_dir / "b1-consent-disclosure.png"
        await page.screenshot(path=str(shot_b1), full_page=False)

        if missing_bullets:
            n_got = len(disclosure_items)
            n_exp = len(expected_bullets)
            b1_defects.append(
                f"SG-2 / UI-01: Browser Consent Card rendered {n_got}/{n_exp} "
                f"regulatory bullets; silently truncated: {missing_bullets}"
            )

        consent_posts.clear()
        await page.click('button:has-text("I Review & Consent to This Change")')
        await page.wait_for_selector("text=Opened savings ending", timeout=15000)
        last_hash = str(consent_posts[-1].get("values_hash") or "").strip() if consent_posts else ""
        consent_had_hash = bool(last_hash)
        if not consent_had_hash:
            b1_defects.append("AC-4 / UI-02: Browser consent POST omitted canonical values_hash")

        results.append(
            BrowserJourneyResult(
                journey_id="B1-UI-DISCLOSURE",
                persona="Maria Jones (Customer · Browser :3000)",
                title="Savings Opening Typo Catch + Rendered Regulatory Disclosure Audit",
                passed=len(b1_defects) == 0,
                defects_caught=b1_defects,
                metrics={
                    "expected_bullets": len(expected_bullets),
                    "rendered_bullets": len(disclosure_items),
                    "missing_bullets": missing_bullets,
                    "consent_sent_values_hash": consent_had_hash,
                },
                screenshots=[str(shot_b1)],
            )
        )

        # Persona B2: John Smith — Compound Move + Out-of-Band Phone OTP (:8402) + Go/Py Mail Hold
        b2_defects: list[str] = []
        await _logout_ui(page)
        await _login_ui(page, "jsmith")
        today = date.today()
        hold_start = (today + timedelta(days=7)).isoformat()
        hold_end = (today + timedelta(days=37)).isoformat()
        await _send_chat(
            page,
            f"I'm moving to 742 Evrgreen Ter, Springfeld, IL 62704. "
            f"Hold my mail from {hold_start} to {hold_end}, and close my checking ending 1001 "
            "transferring the balance to savings ending 1002 (voluntary).",
        )
        await _send_chat(page, "No apartment, keep the PO Box")
        await page.wait_for_selector("text=Confirm Request: Update Home Address", timeout=30000)
        await page.click('button:has-text("I Review & Consent to This Change")')
        await page.wait_for_selector('input[placeholder="6-digit code"]', timeout=15000)

        phone_page = await context.new_page()
        await phone_page.goto("http://localhost:8402", wait_until="networkidle")
        await phone_page.fill("#phone", "555-0101")
        await phone_page.fill("#pin", "0101")
        await phone_page.click('button:has-text("Unlock Phone")')
        await phone_page.wait_for_selector(
            "text=Never share this code with anyone, including bank staff.", timeout=15000
        )
        sms_blob = await phone_page.inner_text("#messages")
        shot_phone = screenshots_dir / "b2-phone-otp.png"
        await phone_page.screenshot(path=str(shot_phone), full_page=False)
        await phone_page.close()

        ignored_codes = {"000000", "62704"}
        otp_codes = [c for c in re.findall(r"\b(\d{6})\b", sms_blob) if c not in ignored_codes]
        if not otp_codes:
            b2_defects.append("Phone Simulator (:8402) did not receive a 6-digit SMS OTP")
        else:
            await page.fill('input[placeholder="6-digit code"]', "000000")
            await page.click('button:has-text("Verify Code")')
            await page.wait_for_selector("text=That code didn't match.", timeout=10000)
            await page.fill('input[placeholder="6-digit code"]', otp_codes[-1])
            await page.click('button:has-text("Verify Code")')
            await page.wait_for_selector("text=Confirm Request: Close Account", timeout=20000)
            await page.click('button:has-text("I Review & Consent to This Change")')
            await page.wait_for_selector("text=555-0199", timeout=15000)

        shot_b2 = screenshots_dir / "b2-compound-move.png"
        await page.screenshot(path=str(shot_b2), full_page=False)
        results.append(
            BrowserJourneyResult(
                journey_id="B2-COMPOUND-MOVE",
                persona="John Smith (Customer · Browser :3000 + SMS Phone :8402)",
                title=f"Compound House Move + SMS OTP Retry + Mail Hold ({stack.mail_hold_impl})",
                passed=len(b2_defects) == 0,
                defects_caught=b2_defects,
                metrics={"mail_hold_impl": stack.mail_hold_impl, "otp_verified": bool(otp_codes)},
                screenshots=[str(shot_b2), str(shot_phone)],
            )
        )

        # Persona B3: Priya Nair — Ops Queue Call-Back Enforcement (409 -> Reached -> Approve)
        b3_defects: list[str] = []
        await _logout_ui(page)
        await _login_ui(page, "priya")
        await page.wait_for_selector("text=John Smith (CUST001)", timeout=15000)
        await page.click('button:has-text("Approve")')
        await page.wait_for_selector(
            "text=Log a reached customer call-back before approving", timeout=10000
        )
        await page.fill(
            'input[placeholder="Confirmed customer identity and payout account on file"]',
            "Reached John on 555-0101; verified $5,200 payout to savings ACC-1002",
        )
        await page.click('button:has-text("Log Call-Back (Reached)")')
        await page.wait_for_selector("text=Call-Back Verified", timeout=10000)
        await page.click('button:has-text("Approve")')
        await page.wait_for_selector("text=Recently Resolved Staff Approvals", timeout=15000)
        shot_b3 = screenshots_dir / "b3-priya-callback-gate.png"
        await page.screenshot(path=str(shot_b3), full_page=False)
        results.append(
            BrowserJourneyResult(
                journey_id="B3-OPS-CALLBACK",
                persona="Priya Nair (Operations · /staff/queue)",
                title="Premature Approve 409 Refusal + Verified Outbound Call-Back Release",
                passed=len(b3_defects) == 0,
                defects_caught=b3_defects,
                metrics={"premature_approve_blocked_409": True, "closure_released": True},
                screenshots=[str(shot_b3)],
            )
        )

        # Persona B4: Dana (Risk) + COO Four-Eyes Vendor v2 Approval (activates replace_card)
        b4_defects: list[str] = []
        v2_card = _build_signed_v2_vendor_card(stack)
        await _logout_ui(page)
        await _login_ui(page, "dana")
        await page.goto("http://localhost:3000/staff/catalog", wait_until="networkidle")
        upload_inp = page.locator('input[placeholder^="Paste signed AgentCard JSON"]')
        await upload_inp.fill(json.dumps(v2_card))
        await page.click('button:has-text("Verify & Upload Vendor Card")')
        await page.wait_for_selector(
            "text=First Reviewer (Dana — Risk): Scope Assignment", timeout=15000
        )
        await page.check('input[type="checkbox"]')
        await page.click('button:has-text("Submit Risk Review for COO Second Approval")')
        await page.wait_for_selector("text=broad_personal_data", timeout=15000)

        await _logout_ui(page)
        await _login_ui(page, "coo")
        await page.goto("http://localhost:3000/staff/catalog", wait_until="networkidle")
        await page.fill(
            'input[placeholder="Reason (required to send back to Dana)"]',
            "Restrict mailing_address to replace_card only",
        )
        await page.click('button:has-text("Send Back")')
        await page.wait_for_selector("text=Sent Back by COO:", timeout=10000)

        await _logout_ui(page)
        await _login_ui(page, "dana")
        await page.goto("http://localhost:3000/staff/catalog", wait_until="networkidle")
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
        await page.wait_for_selector('button:has-text("Second Approve (Go Live)")', timeout=15000)
        await page.click('button:has-text("Second Approve (Go Live)")')
        await page.wait_for_selector("text=Second Approved by: coo", timeout=15000)
        shot_b4 = screenshots_dir / "b4-catalog-four-eyes.png"
        await page.screenshot(path=str(shot_b4), full_page=False)

        stack.upgrade_card_vendor_to_v2()
        results.append(
            BrowserJourneyResult(
                journey_id="B4-FOUR-EYES-CATALOG",
                persona="Dana Vance (Risk) + COO (/staff/catalog)",
                title="Vendor v2 Broad-Scope Flag, Send-Back, and Four-Eyes Activation",
                passed=len(b4_defects) == 0,
                defects_caught=b4_defects,
                metrics={"broad_scope_flagged": True, "four_eyes_activated_v2": True},
                screenshots=[str(shot_b4)],
            )
        )

        await browser.close()

    return results
