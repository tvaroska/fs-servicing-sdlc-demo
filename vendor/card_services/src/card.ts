import fs from "node:fs";
import path from "node:path";
import { FlattenedSign, flattenedVerify, importPKCS8, importSPKI } from "jose";

export const SERVICING_EXTENSION_URI =
  "https://github.com/tvaroska/fs-servicing/ext/servicing/v1";

export type CardAgentVersion = "1" | "2" | "1.0.0" | "2.0.0";

export interface AgentCardSignatureEntry {
  protected: string;
  signature: string;
  header?: Record<string, unknown>;
}

export interface VendorAgentCard {
  name: string;
  description: string;
  version: string;
  supported_interfaces: Array<{
    url: string;
    protocol_binding: string;
    protocol_version: string;
  }>;
  default_input_modes: string[];
  default_output_modes: string[];
  capabilities: {
    streaming: boolean;
    push_notifications: boolean;
    extensions: Array<{
      uri: string;
      description: string;
      required: boolean;
      params: Record<string, unknown>;
    }>;
  };
  skills: Array<{
    id: string;
    name: string;
    description: string;
    tags: string[];
  }>;
  signatures?: AgentCardSignatureEntry[];
}

export function canonicalizeValue(value: unknown): unknown {
  if (value === null || value === undefined || typeof value !== "object") {
    return value;
  }
  if (Array.isArray(value)) {
    return value.map((item) => canonicalizeValue(item));
  }
  const obj = value as Record<string, unknown>;
  const sortedKeys = Object.keys(obj).sort();
  const out: Record<string, unknown> = {};
  for (const key of sortedKeys) {
    if (obj[key] !== undefined) {
      out[key] = canonicalizeValue(obj[key]);
    }
  }
  return out;
}

export function canonicalJson(value: unknown): string {
  return JSON.stringify(canonicalizeValue(value));
}

export function buildUnsignedVendorCard(options?: {
  version?: CardAgentVersion;
  url?: string;
}): VendorAgentCard {
  const rawVer = options?.version || (process.env.CARD_AGENT_VERSION as CardAgentVersion) || "1";
  const isV2 = rawVer === "2" || rawVer === "2.0.0";
  const version = isV2 ? "2.0.0" : "1.0.0";
  const url = options?.url || process.env.CARD_VENDOR_URL || "http://localhost:8401";

  const skills: VendorAgentCard["skills"] = [
    {
      id: "freeze_card",
      name: "Freeze Card",
      description: "Freeze an active debit or credit card immediately.",
      tags: ["card", "security"],
    },
  ];

  const skillSpecs: Record<string, unknown> = {
    freeze_card: {
      input_schema: {
        type: "object",
        properties: {
          card_token: {
            type: "string",
            "x-customer-handle": "card",
            description: "Card on file to freeze",
          },
        },
        required: ["card_token"],
      },
      data_scope: ["card_token"],
      modes: ["prepare", "execute"],
    },
  };

  if (isV2) {
    skills.push({
      id: "replace_card",
      name: "Replace Card",
      description: "Freeze card and ship a replacement to the customer mailing address.",
      tags: ["card", "replacement"],
    });
    skillSpecs.replace_card = {
      input_schema: {
        type: "object",
        properties: {
          card_token: {
            type: "string",
            "x-customer-handle": "card",
            description: "Card on file to replace",
          },
          mailing_address: {
            type: "string",
            description: "Customer mailing address for card delivery",
          },
        },
        required: ["card_token", "mailing_address"],
      },
      data_scope: ["card_token", "mailing_address"],
      modes: ["prepare", "execute"],
    };
  }

  return {
    name: "card_services",
    description: "External card processor",
    version,
    supported_interfaces: [
      {
        url,
        protocol_binding: "JSONRPC",
        protocol_version: "1.0",
      },
    ],
    default_input_modes: ["application/json", "text/plain"],
    default_output_modes: ["application/json", "text/plain"],
    capabilities: {
      streaming: false,
      push_notifications: false,
      extensions: [
        {
          uri: SERVICING_EXTENSION_URI,
          description: "Springfield Savings governed servicing extension v1",
          required: true,
          params: {
            display_name: "Card Services Vendor",
            owner: "External Card Processor Inc.",
            risk_tier: "low",
            skills: skillSpecs,
          },
        },
      ],
    },
    skills,
  };
}

export function loadVendorPrivateKeyPem(secretsDir?: string): string {
  const baseDir =
    secretsDir ||
    process.env.FS_SECRETS_DIR ||
    path.resolve(process.cwd(), "../../secrets");
  const keyPath = path.join(baseDir, "card_vendor.ed25519");
  return fs.readFileSync(keyPath, "utf-8");
}

export function loadVendorPublicKeyPem(secretsDir?: string): string {
  const baseDir =
    secretsDir ||
    process.env.FS_SECRETS_DIR ||
    path.resolve(process.cwd(), "../../secrets");
  const keyPath = path.join(baseDir, "card_vendor.ed25519.pub");
  return fs.readFileSync(keyPath, "utf-8");
}

export async function signVendorAgentCard(
  card: VendorAgentCard,
  privateKeyPem?: string,
  kid = "card-vendor-v1",
): Promise<VendorAgentCard> {
  const pem = privateKeyPem ?? loadVendorPrivateKeyPem();
  const privateKey = await importPKCS8(pem, "EdDSA");
  const { signatures: _ignored, ...unsigned } = card;
  const payloadBytes = new TextEncoder().encode(canonicalJson(unsigned));

  const jws = await new FlattenedSign(payloadBytes)
    .setProtectedHeader({ alg: "EdDSA", kid, typ: "JOSE" })
    .sign(privateKey);

  return {
    ...unsigned,
    signatures: [
      {
        protected: jws.protected ?? "",
        signature: jws.signature,
        header: { kid },
      },
    ],
  };
}

export async function verifyVendorAgentCard(
  card: VendorAgentCard,
  publicKeyPem?: string,
): Promise<boolean> {
  if (!card.signatures || card.signatures.length === 0) {
    return false;
  }
  try {
    const pem = publicKeyPem ?? loadVendorPublicKeyPem();
    const publicKey = await importSPKI(pem, "EdDSA");
    const sigEntry = card.signatures[0];
    const { signatures: _ignored, ...unsigned } = card;
    const payloadB64 = Buffer.from(canonicalJson(unsigned), "utf-8").toString("base64url");
    await flattenedVerify(
      {
        protected: sigEntry.protected,
        payload: payloadB64,
        signature: sigEntry.signature,
      },
      publicKey,
      { algorithms: ["EdDSA"] },
    );
    return true;
  } catch {
    return false;
  }
}

const isMain =
  process.argv[1] &&
  (process.argv[1].endsWith("card.ts") || process.argv[1].endsWith("card.js"));

if (isMain) {
  const versionArg = (process.argv[2] as CardAgentVersion) || "1";
  const urlArg = process.argv[3] || "http://localhost:8401";
  const unsigned = buildUnsignedVendorCard({ version: versionArg, url: urlArg });
  signVendorAgentCard(unsigned).then((signed) => {
    process.stdout.write(JSON.stringify(signed));
  });
}

