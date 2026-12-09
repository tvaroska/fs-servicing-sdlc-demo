import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import type { AddressInfo } from "node:net";
import os from "node:os";
import path from "node:path";
import { after, before, beforeEach, describe, it } from "node:test";
import { importSPKI, jwtVerify } from "jose";

import {
  DELETE as deleteSession,
  GET as getSession,
  POST as postSession,
} from "../src/app/api/session/route";
import {
  GET as getChannel,
  POST as postChannel,
} from "../src/app/api/channel/[...path]/route";
import {
  GET as getStaff,
  POST as postStaff,
} from "../src/app/api/staff/[...path]/route";
import {
  AGENT_IDENTITY_AUDIENCE,
  HEADER_AGENT_IDENTITY,
  HEADER_IDENTITY,
  IDENTITY_AUDIENCE,
  IDENTITY_COOKIE,
  IDENTITY_ISSUER,
} from "../src/lib/server-auth";
import {
  buildCustomerHandleLabels,
  extractDisclosureLines,
  formatCustomerFieldValue,
} from "../src/components/chat-formatting";

declare global {
  var __TEST_COOKIES__: Map<string, string> | undefined;
}

interface CapturedUpstream {
  method: string;
  url: string;
  identityHeader: string | undefined;
  agentIdentityHeader: string | undefined;
  body: string;
}

describe("Next.js BFF API route handlers (/api/session, /api/channel, /api/staff)", () => {
  let tmpSecretsDir = "";
  let publicKeyPem = "";
  let prevSecretsDir: string | undefined;
  let prevChannelUrl: string | undefined;
  let upstreamServer: http.Server;
  let capturedRequests: CapturedUpstream[] = [];

  before(async () => {
    prevSecretsDir = process.env.FS_SECRETS_DIR;
    prevChannelUrl = process.env.FS_CHANNEL_URL;

    tmpSecretsDir = fs.mkdtempSync(path.join(os.tmpdir(), "fs-ui-bff-test-"));
    const { privateKey, publicKey } = crypto.generateKeyPairSync("ed25519");
    const privatePem = privateKey
      .export({ type: "pkcs8", format: "pem" })
      .toString();
    publicKeyPem = publicKey
      .export({ type: "spki", format: "pem" })
      .toString();
    fs.writeFileSync(
      path.join(tmpSecretsDir, "web_identity.ed25519"),
      privatePem
    );
    fs.writeFileSync(
      path.join(tmpSecretsDir, "web_identity.ed25519.pub"),
      publicKeyPem
    );
    process.env.FS_SECRETS_DIR = tmpSecretsDir;

    upstreamServer = http.createServer(async (req, res) => {
      const chunks: Buffer[] = [];
      for await (const chunk of req) {
        chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk));
      }
      const rawBody = Buffer.concat(chunks).toString("utf-8");
      const rawId = req.headers[HEADER_IDENTITY];
      const rawAgentId = req.headers[HEADER_AGENT_IDENTITY];
      capturedRequests.push({
        method: req.method ?? "GET",
        url: req.url ?? "/",
        identityHeader: Array.isArray(rawId) ? rawId[0] : rawId,
        agentIdentityHeader: Array.isArray(rawAgentId)
          ? rawAgentId[0]
          : rawAgentId,
        body: rawBody,
      });
      res.writeHead(200, { "content-type": "application/json" });
      res.end(
        JSON.stringify({
          forwarded: true,
          path: req.url,
          method: req.method,
        })
      );
    });

    await new Promise<void>((resolve) =>
      upstreamServer.listen(0, "127.0.0.1", resolve)
    );
    const port = (upstreamServer.address() as AddressInfo).port;
    process.env.FS_CHANNEL_URL = `http://127.0.0.1:${port}`;
  });

  after(async () => {
    await new Promise<void>((resolve) => upstreamServer.close(() => resolve()));
    fs.rmSync(tmpSecretsDir, { recursive: true, force: true });
    if (prevSecretsDir === undefined) {
      delete process.env.FS_SECRETS_DIR;
    } else {
      process.env.FS_SECRETS_DIR = prevSecretsDir;
    }
    if (prevChannelUrl === undefined) {
      delete process.env.FS_CHANNEL_URL;
    } else {
      process.env.FS_CHANNEL_URL = prevChannelUrl;
    }
  });

  beforeEach(() => {
    globalThis.__TEST_COOKIES__ = new Map<string, string>();
    capturedRequests = [];
  });

  it("enforces /api/session login validation, HttpOnly cookie minting, verification, and sign-out", async () => {
    const badJson = await postSession(
      new Request("http://localhost:3000/api/session", {
        method: "POST",
        body: "{bad-json",
      })
    );
    assert.equal(badJson.status, 400);

    const missingCreds = await postSession(
      new Request("http://localhost:3000/api/session", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ username: "jsmith" }),
      })
    );
    assert.equal(missingCreds.status, 400);

    const wrongPwd = await postSession(
      new Request("http://localhost:3000/api/session", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ username: "jsmith", password: "wrong" }),
      })
    );
    assert.equal(wrongPwd.status, 401);

    const okLogin = await postSession(
      new Request("http://localhost:3000/api/session", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ username: "jsmith", password: "password123" }),
      })
    );
    assert.equal(okLogin.status, 200);
    const loginBody = (await okLogin.json()) as {
      authenticated: boolean;
      session: { sub: string; role: string };
    };
    assert.equal(loginBody.authenticated, true);
    assert.equal(loginBody.session.sub, "CUST001");
    assert.equal(loginBody.session.role, "customer");

    const setCookie = okLogin.headers.get("set-cookie") ?? "";
    assert.match(setCookie, /fs_identity=/);
    assert.match(setCookie, /HttpOnly/i);
    assert.match(setCookie, /SameSite=lax/i);
    assert.match(setCookie, /Max-Age=900/);

    const mintedToken = setCookie.split(";")[0]?.split("=")[1] ?? "";
    assert.ok(mintedToken.length > 20);
    const pubKey = await importSPKI(publicKeyPem, "EdDSA");
    const verified = await jwtVerify(mintedToken, pubKey, {
      issuer: IDENTITY_ISSUER,
      audience: IDENTITY_AUDIENCE,
      algorithms: ["EdDSA"],
    });
    assert.equal(verified.payload.sub, "CUST001");
    assert.equal(verified.payload.role, "customer");

    // GET /api/session with unauthenticated / tampered cookie vs valid cookie
    const unauthGet = await getSession();
    assert.equal(
      ((await unauthGet.json()) as { authenticated: boolean }).authenticated,
      false
    );

    globalThis.__TEST_COOKIES__?.set(IDENTITY_COOKIE, "tampered.jwt.token");
    const tamperedGet = await getSession();
    assert.equal(
      ((await tamperedGet.json()) as { authenticated: boolean }).authenticated,
      false
    );

    globalThis.__TEST_COOKIES__?.set(IDENTITY_COOKIE, mintedToken);
    const authGet = await getSession();
    const authGetBody = (await authGet.json()) as {
      authenticated: boolean;
      session: { sub: string };
    };
    assert.equal(authGetBody.authenticated, true);
    assert.equal(authGetBody.session.sub, "CUST001");

    const logout = await deleteSession();
    assert.equal(logout.status, 200);
    assert.match(logout.headers.get("set-cookie") ?? "", /Max-Age=0/);
  });

  it("blocks unauthenticated /api/channel calls and mints fresh x-fs-identity JWS for customers", async () => {
    const unauth = await getChannel(
      new Request("http://localhost:3000/api/channel/conversations"),
      { params: Promise.resolve({ path: ["conversations"] }) }
    );
    assert.equal(unauth.status, 401);
    assert.equal(capturedRequests.length, 0);

    const login = await postSession(
      new Request("http://localhost:3000/api/session", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ username: "jsmith", password: "password123" }),
      })
    );
    const cookieTok =
      (login.headers.get("set-cookie") ?? "").split(";")[0]?.split("=")[1] ??
      "";
    globalThis.__TEST_COOKIES__?.set(IDENTITY_COOKIE, cookieTok);

    const proxied = await postChannel(
      new Request("http://localhost:3000/api/channel/conversations?limit=5", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ message: "hello" }),
      }),
      { params: Promise.resolve({ path: ["conversations"] }) }
    );
    assert.equal(proxied.status, 200);
    assert.equal(capturedRequests.length, 1);
    const req = capturedRequests[0];
    assert.equal(req?.method, "POST");
    assert.equal(req?.url, "/conversations?limit=5");
    assert.equal(req?.body, JSON.stringify({ message: "hello" }));
    assert.ok(req?.identityHeader);
    assert.notEqual(req?.identityHeader, cookieTok);

    const pubKey = await importSPKI(publicKeyPem, "EdDSA");
    const forwardedJwt = await jwtVerify(req?.identityHeader ?? "", pubKey, {
      issuer: IDENTITY_ISSUER,
      audience: IDENTITY_AUDIENCE,
      algorithms: ["EdDSA"],
    });
    assert.equal(forwardedJwt.payload.sub, "CUST001");
    assert.equal(forwardedJwt.payload.role, "customer");
    assert.ok(req?.agentIdentityHeader);
    assert.notEqual(req?.agentIdentityHeader, req?.identityHeader);
    const agentJwt = await jwtVerify(req?.agentIdentityHeader ?? "", pubKey, {
      issuer: IDENTITY_ISSUER,
      audience: AGENT_IDENTITY_AUDIENCE,
      algorithms: ["EdDSA"],
    });
    assert.equal(agentJwt.payload.sub, "CUST001");
    assert.equal(agentJwt.payload.role, "customer");
  });

  it("formats consent card labels solely from customer records for handle fields only", () => {
    const labels = buildCustomerHandleLabels({
      customer_id: "CUST001",
      username: "jsmith",
      full_name: "John Smith",
      email: "john@example.com",
      phone: "555-0101",
      addresses: [],
      accounts: [
        {
          account_id: "ACC-1001",
          type: "checking",
          balance: "5200.00",
          debit_card_token: "tok_deb_1001",
        },
      ],
      cards: [
        {
          card_id: "tok_cc_4821",
          type: "credit",
          last4: "4821",
          status: "active",
        },
      ],
    });
    assert.equal(
      formatCustomerFieldValue("account_id", "ACC-1001", labels),
      "checking ending 1001"
    );
    assert.equal(
      formatCustomerFieldValue("card_token", "tok_cc_4821", labels),
      "credit card ending 4821"
    );
    // Non-handle fields always display the exact signed value even if it looks like an ID or handle key.
    assert.equal(
      formatCustomerFieldValue("street", "1 Mallory Way", labels),
      "1 Mallory Way"
    );
    assert.equal(
      formatCustomerFieldValue("street", "ACC-1001", labels),
      "ACC-1001"
    );
    assert.equal(
      formatCustomerFieldValue("mailing_address", "tok_cc_4821", labels),
      "tok_cc_4821"
    );
  });

  it("renders all 5 regulatory disclosure bullets from savings-v1.md without truncation (UI-01 / SG-2)", () => {
    const rawDisclosure = fs.readFileSync(
      path.resolve(process.cwd(), "..", "config", "disclosures", "savings-v1.md"),
      "utf-8"
    );
    const lines = extractDisclosureLines({
      approval_id: "appr_disc_1",
      action: "open_account",
      specialist: "open_account",
      values: { account_type: "savings", initial_deposit: "750.00" },
      reasons: [],
      required_steps: ["consent"],
      completed_steps: [],
      disclosure: "savings-v1",
      display: {
        disclosure_id: "savings-v1",
        disclosure: rawDisclosure,
      },
    });
    assert.equal(lines.length, 5);
    assert.ok(lines.some((line) => line.includes("Source-of-Funds Review")));
  });

  it("enforces 401/403 customer-vs-staff boundary on /api/staff and routes staff to channel proxies", async () => {
    const unauth = await getStaff(
      new Request("http://localhost:3000/api/staff/queue"),
      { params: Promise.resolve({ path: ["queue"] }) }
    );
    assert.equal(unauth.status, 401);

    // Customer cookie must be rejected with 403 Staff role required
    const custLogin = await postSession(
      new Request("http://localhost:3000/api/session", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ username: "jsmith", password: "password123" }),
      })
    );
    const custTok =
      (custLogin.headers.get("set-cookie") ?? "").split(";")[0]?.split("=")[1] ??
      "";
    globalThis.__TEST_COOKIES__?.set(IDENTITY_COOKIE, custTok);

    const custBlocked = await getStaff(
      new Request("http://localhost:3000/api/staff/queue"),
      { params: Promise.resolve({ path: ["queue"] }) }
    );
    assert.equal(custBlocked.status, 403);
    assert.equal(capturedRequests.length, 0);

    // Staff cookie (`priya`) succeeds and splits records vs control-plane proxy paths
    const staffLogin = await postSession(
      new Request("http://localhost:3000/api/session", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ username: "priya", password: "password123" }),
      })
    );
    const staffTok =
      (staffLogin.headers.get("set-cookie") ?? "")
        .split(";")[0]
        ?.split("=")[1] ?? "";
    globalThis.__TEST_COOKIES__?.set(IDENTITY_COOKIE, staffTok);

    const cpRes = await postStaff(
      new Request("http://localhost:3000/api/staff/queue/appr_1/callback", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ outcome: "reached" }),
      }),
      { params: Promise.resolve({ path: ["queue", "appr_1", "callback"] }) }
    );
    assert.equal(cpRes.status, 200);
    assert.equal(
      capturedRequests[0]?.url,
      "/proxy/control-plane/queue/appr_1/callback"
    );

    const recRes = await getStaff(
      new Request("http://localhost:3000/api/staff/records/audit/scorecard"),
      { params: Promise.resolve({ path: ["records", "audit", "scorecard"] }) }
    );
    assert.equal(recRes.status, 200);
    assert.equal(capturedRequests[1]?.url, "/proxy/records/audit/scorecard");

    const pubKey = await importSPKI(publicKeyPem, "EdDSA");
    const staffJwt = await jwtVerify(
      capturedRequests[1]?.identityHeader ?? "",
      pubKey,
      {
        issuer: IDENTITY_ISSUER,
        audience: IDENTITY_AUDIENCE,
        algorithms: ["EdDSA"],
      }
    );
    assert.equal(staffJwt.payload.sub, "priya");
    assert.equal(staffJwt.payload.role, "ops");
  });
});
