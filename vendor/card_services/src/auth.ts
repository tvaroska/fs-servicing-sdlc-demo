import fs from "node:fs";
import path from "node:path";

function extractYamlValue(filePath: string, key: string): string | undefined {
  if (!fs.existsSync(filePath)) {
    return undefined;
  }
  const content = fs.readFileSync(filePath, "utf-8");
  const regex = new RegExp(`^\\s*${key}\\s*:\\s*['"]?([^'"\\s#]+)['"]?`, "m");
  const match = content.match(regex);
  return match?.[1]?.trim();
}

export function loadExpectedCredential(secretsDir?: string): string {
  const fromEnv = process.env.CARD_VENDOR_CREDENTIAL?.trim();
  if (fromEnv) {
    return fromEnv;
  }
  const baseDir =
    secretsDir ||
    process.env.FS_SECRETS_DIR ||
    path.resolve(process.cwd(), "../../secrets");

  const fromServiceBundle = extractYamlValue(
    path.join(baseDir, "services", "card_vendor.yaml"),
    "card_vendor_credential",
  );
  if (fromServiceBundle) {
    return fromServiceBundle;
  }

  const fromEgressKeys = extractYamlValue(
    path.join(baseDir, "egress_keys.yaml"),
    "card_vendor_credential",
  );
  if (fromEgressKeys) {
    return fromEgressKeys;
  }

  throw new Error(
    `Missing card_vendor_credential in CARD_VENDOR_CREDENTIAL or ${baseDir}. Run python scripts/gen_keys.py.`,
  );
}

export function verifyBankCredential(
  authorizationHeader: string | undefined,
  expectedCredential?: string,
): boolean {
  if (!authorizationHeader) {
    return false;
  }
  const trimmed = authorizationHeader.trim();
  if (!trimmed.toLowerCase().startsWith("bearer ")) {
    return false;
  }
  const token = trimmed.slice(7).trim();
  const expected = expectedCredential ?? loadExpectedCredential();
  return Boolean(token && expected && token === expected);
}
