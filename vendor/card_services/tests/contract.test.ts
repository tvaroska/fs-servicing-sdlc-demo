import crypto from "node:crypto";
import type { AddressInfo } from "node:net";
import { describe, expect, it } from "vitest";
import { loadExpectedCredential } from "../src/auth.js";
import {
  buildUnsignedVendorCard,
  SERVICING_EXTENSION_URI,
  signVendorAgentCard,
  verifyVendorAgentCard,
} from "../src/card.js";
import { createVendorServer } from "../src/server.js";
import { CardStore } from "../src/store.js";

function generateEd25519KeyPairPem(): { privatePem: string; publicPem: string } {
  const { privateKey, publicKey } = crypto.generateKeyPairSync("ed25519");
  return {
    privatePem: privateKey.export({ type: "pkcs8", format: "pem" }).toString(),
    publicPem: publicKey.export({ type: "spki", format: "pem" }).toString(),
  };
}

describe("card_services vendor contract (v1 and v2)", () => {
  it("builds and signs v1 and v2 AgentCards with Ed25519 flattened JWS", async () => {
    const { privatePem, publicPem } = generateEd25519KeyPairPem();

    const v1Unsigned = buildUnsignedVendorCard({ version: "1", url: "http://localhost:8401" });
    expect(v1Unsigned.version).toBe("1.0.0");
    expect(v1Unsigned.skills.map((s) => s.id)).toEqual(["freeze_card"]);
    expect(v1Unsigned.capabilities.extensions[0]?.uri).toBe(SERVICING_EXTENSION_URI);

    const v1Signed = await signVendorAgentCard(v1Unsigned, privatePem);
    expect(v1Signed.signatures).toHaveLength(1);
    expect(await verifyVendorAgentCard(v1Signed, publicPem)).toBe(true);

    // Tampering with the card invalidates the signature
    const tampered = { ...v1Signed, version: "9.9.9" };
    expect(await verifyVendorAgentCard(tampered, publicPem)).toBe(false);

    const v2Unsigned = buildUnsignedVendorCard({ version: "2", url: "http://localhost:8401" });
    expect(v2Unsigned.version).toBe("2.0.0");
    expect(v2Unsigned.skills.map((s) => s.id)).toEqual(["freeze_card", "replace_card"]);
    const v2Signed = await signVendorAgentCard(v2Unsigned, privatePem);
    expect(await verifyVendorAgentCard(v2Signed, publicPem)).toBe(true);
  });

  it("enforces bank credential, executes freeze_card (v1) and replace_card (v2), and reconciles", async () => {
    const { privatePem } = generateEd25519KeyPairPem();
    const store = new CardStore();
    const { server } = await createVendorServer({
      store,
      version: "2",
      expectedCredential: "cred_test_bank_123",
      privateKeyPem: privatePem,
    });

    await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
    const port = (server.address() as AddressInfo).port;
    const baseUrl = `http://127.0.0.1:${port}`;

    try {
      // 1. Agent card endpoint is public
      const cardRes = await fetch(`${baseUrl}/.well-known/agent-card.json`);
      expect(cardRes.status).toBe(200);
      const cardJson = (await cardRes.json()) as { version: string };
      expect(cardJson.version).toBe("2.0.0");

      // 2. Missing credential is refused with 403
      const unauthRes = await fetch(`${baseUrl}/`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ jsonrpc: "2.0", id: "1", method: "SendMessage", params: {} }),
      });
      expect(unauthRes.status).toBe(403);

      // 2b. Legacy A2A v0.3 method `message/send` is rejected (-32601)
      const legacyRes = await fetch(`${baseUrl}/`, {
        method: "POST",
        headers: {
          "content-type": "application/json",
          authorization: "Bearer cred_test_bank_123",
        },
        body: JSON.stringify({ jsonrpc: "2.0", id: "legacy_1", method: "message/send", params: {} }),
      });
      expect(legacyRes.status).toBe(200);
      const legacyBody = (await legacyRes.json()) as { error?: { code: number } };
      expect(legacyBody.error?.code).toBe(-32601);

      // 3. Prepare freeze_card
      const prepRes = await fetch(`${baseUrl}/`, {
        method: "POST",
        headers: {
          "content-type": "application/json",
          authorization: "Bearer cred_test_bank_123",
        },
        body: JSON.stringify({
          jsonrpc: "2.0",
          id: "req_prep_1",
          method: "SendMessage",
          params: {
            metadata: { "vendor.call_id": "vcall_01HTESTPREP" },
            message: {
              messageId: "m1",
              role: "ROLE_USER",
              parts: [
                {
                  data: {
                    mode: "prepare",
                    skill: "freeze_card",
                    values: { card_token: "tok_cc_4821" },
                  },
                },
              ],
            },
          },
        }),
      });
      expect(prepRes.status).toBe(200);
      const prepBody = (await prepRes.json()) as {
        result: {
          status: { state: string };
          artifacts: Array<{ parts: Array<{ data: { status: string } }> }>;
        };
      };
      expect(prepBody.result.status.state).toBe("TASK_STATE_COMPLETED");
      expect(prepBody.result.artifacts[0]?.parts[0]?.data.status).toBe("ready");

      // 4. Execute freeze_card
      const execRes = await fetch(`${baseUrl}/`, {
        method: "POST",
        headers: {
          "content-type": "application/json",
          authorization: "Bearer cred_test_bank_123",
        },
        body: JSON.stringify({
          jsonrpc: "2.0",
          id: "req_exec_1",
          method: "SendMessage",
          params: {
            metadata: { "vendor.call_id": "vcall_01HTESTEXEC" },
            message: {
              messageId: "m2",
              role: "ROLE_USER",
              parts: [
                {
                  data: {
                    mode: "execute",
                    skill: "freeze_card",
                    values: { card_token: "tok_cc_4821" },
                  },
                },
              ],
            },
          },
        }),
      });
      expect(execRes.status).toBe(200);
      const execBody = (await execRes.json()) as {
        result: {
          artifacts: Array<{
            parts: Array<{
              data: { status: string; receipt: { receipt_id: string; after: { status: string } } };
            }>;
          }>;
        };
      };
      const execData = execBody.result.artifacts[0]?.parts[0]?.data;
      expect(execData?.status).toBe("completed");
      expect(execData?.receipt.after.status).toBe("frozen");

      // 5. Execute replace_card on v2
      const repRes = await fetch(`${baseUrl}/`, {
        method: "POST",
        headers: {
          "content-type": "application/json",
          authorization: "Bearer cred_test_bank_123",
        },
        body: JSON.stringify({
          jsonrpc: "2.0",
          id: "req_rep_1",
          method: "SendMessage",
          params: {
            metadata: { "vendor.call_id": "vcall_01HTESTREPL" },
            message: {
              messageId: "m3",
              role: "ROLE_USER",
              parts: [
                {
                  data: {
                    mode: "execute",
                    skill: "replace_card",
                    values: {
                      card_token: "tok_cc_4821",
                      mailing_address: "742 Evergreen Ter, Springfield, IL 62704",
                    },
                  },
                },
              ],
            },
          },
        }),
      });
      expect(repRes.status).toBe(200);

      // 6. Reconciliation endpoint
      const recRes = await fetch(`${baseUrl}/reconciliation`, {
        headers: { authorization: "Bearer cred_test_bank_123" },
      });
      expect(recRes.status).toBe(200);
      const recJson = (await recRes.json()) as {
        cards: Array<{ card_token: string; status: string }>;
        calls: Array<{ vendor_call_id: string }>;
      };
      const cc4821 = recJson.cards.find((c) => c.card_token === "tok_cc_4821");
      expect(cc4821?.status).toBe("replaced");
      expect(recJson.calls.map((c) => c.vendor_call_id)).toEqual([
        "vcall_01HTESTPREP",
        "vcall_01HTESTEXEC",
        "vcall_01HTESTREPL",
      ]);
    } finally {
      await new Promise<void>((resolve) => server.close(() => resolve()));
    }
  });

  it("fails closed when card_vendor_credential is missing", () => {
    const prevCred = process.env.CARD_VENDOR_CREDENTIAL;
    const prevDir = process.env.FS_SECRETS_DIR;
    delete process.env.CARD_VENDOR_CREDENTIAL;
    delete process.env.FS_SECRETS_DIR;
    try {
      expect(() => loadExpectedCredential("/nonexistent/fs-servicing-secrets")).toThrow(
        /Missing card_vendor_credential/,
      );
    } finally {
      if (prevCred !== undefined) process.env.CARD_VENDOR_CREDENTIAL = prevCred;
      if (prevDir !== undefined) process.env.FS_SECRETS_DIR = prevDir;
    }
  });
});
