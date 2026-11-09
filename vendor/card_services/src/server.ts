import http from "node:http";
import { AGENT_CARD_PATH, type Message, type Task } from "@a2a-js/sdk";
import {
  type AgentExecutor,
  type ExecutionEventBus,
  type RequestContext,
} from "@a2a-js/sdk/server";
import { loadExpectedCredential, verifyBankCredential } from "./auth.js";
import {
  buildUnsignedVendorCard,
  type CardAgentVersion,
  signVendorAgentCard,
  type VendorAgentCard,
} from "./card.js";
import { buildReconciliationReport } from "./reconcile.js";
import { CardStore } from "./store.js";

export interface ServicingPayload {
  mode: "prepare" | "execute";
  skill: string;
  values?: Record<string, unknown>;
}

export interface ServiceResult {
  status: "ready" | "completed" | "refused" | "input_required";
  values?: Record<string, unknown>;
  facts?: Record<string, unknown>;
  display?: Record<string, unknown>;
  receipt?: Record<string, unknown>;
  code?: string;
  errors?: string[];
  question?: string;
}

export function executeVendorServicing(
  store: CardStore,
  payload: ServicingPayload,
  vendorCallId: string,
  version: CardAgentVersion = "1",
): ServiceResult {
  const isV2 = version === "2" || version === "2.0.0";
  const allowedSkills = isV2 ? ["freeze_card", "replace_card"] : ["freeze_card"];

  if (!allowedSkills.includes(payload.skill)) {
    return {
      status: "refused",
      code: "unsupported_skill",
      errors: [`Skill '${payload.skill}' is not enabled on card_services v${version}`],
    };
  }

  const values = payload.values ?? {};
  const cardToken = typeof values.card_token === "string" ? values.card_token.trim() : "";
  if (!cardToken) {
    return {
      status: "refused",
      code: "missing_card_token",
      errors: ["card_token is required"],
    };
  }

  const card = store.getCard(cardToken);
  if (!card) {
    return {
      status: "refused",
      code: "card_not_found",
      errors: [`Card token '${cardToken}' was not found at vendor`],
    };
  }

  const nowIso = new Date().toISOString();

  if (payload.skill === "freeze_card") {
    if (payload.mode === "prepare") {
      store.recordPrepare(cardToken, "freeze_card", vendorCallId, nowIso);
      return {
        status: "ready",
        values: { card_token: cardToken },
        facts: {
          card_type: card.card_type,
          last4: card.last4,
          current_status: card.status,
        },
        display: {
          summary: `Freeze ${card.card_type} card ending ${card.last4}`,
        },
      };
    }

    const receiptId = `rcpt_v_${vendorCallId.replace(/^vcall_/, "")}`;
    const updated = store.freezeCard(cardToken, vendorCallId, receiptId, nowIso);
    return {
      status: "completed",
      values: { card_token: cardToken },
      receipt: {
        receipt_id: receiptId,
        action: "freeze_card",
        customer_id: "vendor_tokenized",
        before: { card_token: cardToken, status: card.status },
        after: { card_token: cardToken, status: updated.status },
        at: nowIso,
        vendor_call_id: vendorCallId,
      },
    };
  }

  // replace_card (v2)
  const mailingAddress =
    typeof values.mailing_address === "string" ? values.mailing_address.trim() : "";
  if (!mailingAddress) {
    return {
      status: "refused",
      code: "missing_mailing_address",
      errors: ["mailing_address is required for replace_card"],
    };
  }

  if (payload.mode === "prepare") {
    store.recordPrepare(cardToken, "replace_card", vendorCallId, nowIso);
    return {
      status: "ready",
      values: {
        card_token: cardToken,
        mailing_address: mailingAddress,
      },
      facts: {
        card_type: card.card_type,
        last4: card.last4,
        current_status: card.status,
      },
      display: {
        summary: `Replace ${card.card_type} card ending ${card.last4} and ship to ${mailingAddress}`,
      },
    };
  }

  const receiptId = `rcpt_v_${vendorCallId.replace(/^vcall_/, "")}`;
  const updated = store.replaceCard(
    cardToken,
    mailingAddress,
    vendorCallId,
    receiptId,
    nowIso,
  );
  return {
    status: "completed",
    values: {
      card_token: cardToken,
      mailing_address: mailingAddress,
    },
    receipt: {
      receipt_id: receiptId,
      action: "replace_card",
      customer_id: "vendor_tokenized",
      before: { card_token: cardToken, status: card.status },
      after: {
        card_token: cardToken,
        status: updated.status,
        mailing_address: mailingAddress,
      },
      at: nowIso,
      vendor_call_id: vendorCallId,
    },
  };
}

export class CardServicesExecutor implements AgentExecutor {
  constructor(
    private readonly store: CardStore,
    private readonly version: CardAgentVersion = "1",
  ) {}

  async execute(requestContext: RequestContext, eventBus: ExecutionEventBus): Promise<void> {
    const msg = requestContext.userMessage as Message;
    const rawPart = msg.parts?.[0] as unknown as Record<string, unknown> | undefined;
    const dataPayload = (rawPart?.data ?? {}) as unknown as ServicingPayload;
    const result = executeVendorServicing(
      this.store,
      dataPayload,
      `vcall_${requestContext.taskId}`,
      this.version,
    );
    const task: Task = {
      kind: "task",
      id: requestContext.taskId,
      contextId: requestContext.contextId,
      status: {
        state: result.status === "refused" ? "failed" : "completed",
        timestamp: new Date().toISOString(),
      },
      artifacts: [
        {
          artifactId: `art_${requestContext.taskId}`,
          name: "service_result",
          parts: [{ kind: "data", data: result as unknown as Record<string, unknown> }],
        },
      ],
    };
    eventBus.publish(task);
    eventBus.finished();
  }

  async cancelTask(_taskId: string, eventBus: ExecutionEventBus): Promise<void> {
    eventBus.finished();
  }
}

export interface VendorServerOptions {
  store?: CardStore;
  version?: CardAgentVersion;
  url?: string;
  expectedCredential?: string;
  privateKeyPem?: string;
}

function extractPayloadFromRpcParams(params: Record<string, unknown>): {
  payload: ServicingPayload;
  vendorCallId: string;
} {
  const message = (params.message ?? {}) as Record<string, unknown>;
  const parts = Array.isArray(message.parts)
    ? (message.parts as Array<Record<string, unknown>>)
    : [];
  let dataObj: Record<string, unknown> = {};
  for (const part of parts) {
    if (part && typeof part.data === "object" && part.data !== null) {
      dataObj = part.data as Record<string, unknown>;
      break;
    }
  }
  const topMeta =
    typeof params.metadata === "object" && params.metadata !== null
      ? (params.metadata as Record<string, unknown>)
      : {};
  const msgMeta =
    typeof message.metadata === "object" && message.metadata !== null
      ? (message.metadata as Record<string, unknown>)
      : {};

  const vendorCallId =
    (typeof topMeta["vendor.call_id"] === "string" && topMeta["vendor.call_id"]) ||
    (typeof msgMeta["vendor.call_id"] === "string" && msgMeta["vendor.call_id"]) ||
    "vcall_unknown";

  return {
    payload: {
      mode: dataObj.mode === "execute" ? "execute" : "prepare",
      skill: typeof dataObj.skill === "string" ? dataObj.skill : "",
      values:
        typeof dataObj.values === "object" && dataObj.values !== null
          ? (dataObj.values as Record<string, unknown>)
          : {},
    },
    vendorCallId,
  };
}

export async function createVendorServer(
  options?: VendorServerOptions,
): Promise<{
  server: http.Server;
  store: CardStore;
  signedCard: VendorAgentCard;
}> {
  const store = options?.store ?? new CardStore();
  const version: CardAgentVersion =
    options?.version ?? ((process.env.CARD_AGENT_VERSION as CardAgentVersion) || "1");
  const expectedCred = options?.expectedCredential ?? loadExpectedCredential();
  const unsignedCard = buildUnsignedVendorCard({ version, url: options?.url });
  const signedCard = await signVendorAgentCard(unsignedCard, options?.privateKeyPem);

  const server = http.createServer(async (req, res) => {
    const reqUrl = new URL(req.url ?? "/", "http://localhost");
    const pathname = reqUrl.pathname;

    if (req.method === "GET" && pathname === "/health") {
      res.writeHead(200, { "content-type": "application/json" });
      res.end(
        JSON.stringify({
          status: "ok",
          agent: "card_services",
          version: signedCard.version,
        }),
      );
      return;
    }

    if (
      req.method === "GET" &&
      (pathname === `/${AGENT_CARD_PATH}` || pathname === "/.well-known/agent-card.json")
    ) {
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify(signedCard));
      return;
    }

    if (req.method === "GET" && pathname === "/reconciliation") {
      if (!verifyBankCredential(req.headers.authorization, expectedCred)) {
        res.writeHead(403, { "content-type": "application/json" });
        res.end(JSON.stringify({ error: "invalid_vendor_credential" }));
        return;
      }
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify(buildReconciliationReport(store)));
      return;
    }

    if (req.method === "POST" && pathname === "/") {
      if (!verifyBankCredential(req.headers.authorization, expectedCred)) {
        res.writeHead(403, { "content-type": "application/json" });
        res.end(JSON.stringify({ error: "invalid_vendor_credential" }));
        return;
      }

      const chunks: Buffer[] = [];
      for await (const chunk of req) {
        chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk));
      }
      const rawBody = Buffer.concat(chunks).toString("utf-8");
      let rpcReq: Record<string, unknown>;
      try {
        rpcReq = JSON.parse(rawBody) as Record<string, unknown>;
      } catch {
        res.writeHead(400, { "content-type": "application/json" });
        res.end(JSON.stringify({ error: "invalid_json" }));
        return;
      }

      const rpcId = rpcReq.id ?? "1";
      const method = String(rpcReq.method ?? "");
      if (method !== "SendMessage" && method !== "message/send") {
        res.writeHead(200, { "content-type": "application/json" });
        res.end(
          JSON.stringify({
            jsonrpc: "2.0",
            id: rpcId,
            error: { code: -32601, message: `Unsupported method: ${method}` },
          }),
        );
        return;
      }

      const params =
        typeof rpcReq.params === "object" && rpcReq.params !== null
          ? (rpcReq.params as Record<string, unknown>)
          : {};
      const { payload, vendorCallId } = extractPayloadFromRpcParams(params);
      const serviceResult = executeVendorServicing(store, payload, vendorCallId, version);
      const taskId = `task_${vendorCallId}`;

      res.writeHead(200, { "content-type": "application/json" });
      res.end(
        JSON.stringify({
          jsonrpc: "2.0",
          id: rpcId,
          result: {
            id: taskId,
            contextId: `ctx_${vendorCallId}`,
            status: {
              state:
                serviceResult.status === "refused"
                  ? "TASK_STATE_FAILED"
                  : "TASK_STATE_COMPLETED",
            },
            artifacts: [
              {
                artifactId: `art_${vendorCallId}`,
                name: "service_result",
                parts: [{ data: serviceResult }],
              },
            ],
          },
        }),
      );
      return;
    }

    res.writeHead(404, { "content-type": "application/json" });
    res.end(JSON.stringify({ error: "not_found" }));
  });

  return { server, store, signedCard };
}

const isMain =
  process.argv[1] &&
  (process.argv[1].endsWith("server.ts") || process.argv[1].endsWith("server.js"));

if (isMain) {
  const port = Number(process.env.PORT || "8401");
  createVendorServer().then(({ server }) => {
    server.listen(port, "0.0.0.0");
  });
}
