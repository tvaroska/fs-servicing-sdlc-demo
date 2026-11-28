import crypto from "crypto";
import fs from "fs";
import path from "path";
import bcrypt from "bcryptjs";
import { importPKCS8, importSPKI, jwtVerify, SignJWT } from "jose";
import YAML from "yaml";
import type { Customer, StaffMember, UserRole } from "./types";

export const IDENTITY_COOKIE = "fs_identity";
export const IDENTITY_ISSUER = "springfield-web";
export const IDENTITY_AUDIENCE = "springfield-bank";
export const AGENT_IDENTITY_AUDIENCE = "springfield-agents";
export const HEADER_IDENTITY = "x-fs-identity";
export const HEADER_AGENT_IDENTITY = "x-fs-agent-identity";

export interface SessionPrincipal {
  sub: string;
  role: UserRole;
  kind: "customer" | "staff";
  username: string;
  fullName: string;
  email?: string;
  title?: string;
  customer?: Customer;
  staff?: StaffMember;
}

function getRepoRoot(): string {
  const cwd = process.cwd();
  if (fs.existsSync(path.join(cwd, "config", "customers.yaml"))) {
    return cwd;
  }
  return path.resolve(cwd, "..");
}

function getConfigDir(): string {
  return process.env.FS_CONFIG_DIR || path.join(getRepoRoot(), "config");
}

function getSecretsDir(): string {
  return process.env.FS_SECRETS_DIR || path.join(getRepoRoot(), "secrets");
}

interface RawCustomerRecord {
  customer_id: string;
  username: string;
  password?: string;
  password_hash?: string;
  full_name: string;
  email: string;
  phone: string;
  addresses?: Customer["addresses"];
  accounts?: Customer["accounts"];
  cards?: Customer["cards"];
}

interface RawStaffRecord {
  staff_id: string;
  username: string;
  password?: string;
  password_hash?: string;
  full_name: string;
  role: "ops" | "risk" | "coo" | "auditor";
  title: string;
}

function loadCustomerRecords(): RawCustomerRecord[] {
  const filePath = path.join(getConfigDir(), "customers.yaml");
  const parsed = YAML.parse(fs.readFileSync(filePath, "utf-8")) as {
    customers?: RawCustomerRecord[];
  };
  return parsed.customers ?? [];
}

function loadStaffRecords(): RawStaffRecord[] {
  const filePath = path.join(getConfigDir(), "staff.yaml");
  if (!fs.existsSync(filePath)) {
    return [];
  }
  const parsed = YAML.parse(fs.readFileSync(filePath, "utf-8")) as {
    staff?: RawStaffRecord[];
  };
  return parsed.staff ?? [];
}

function toPublicCustomer(record: RawCustomerRecord): Customer {
  return {
    customer_id: record.customer_id,
    username: record.username,
    full_name: record.full_name,
    email: record.email,
    phone: record.phone,
    addresses: record.addresses ?? [],
    accounts: record.accounts ?? [],
    cards: record.cards ?? [],
  };
}

function toPublicStaff(record: RawStaffRecord): StaffMember {
  return {
    staff_id: record.staff_id,
    username: record.username,
    full_name: record.full_name,
    role: record.role,
    title: record.title,
  };
}

async function verifyPassword(
  candidate: string,
  passwordHash?: string
): Promise<boolean> {
  if (!passwordHash) return false;
  try {
    return await bcrypt.compare(candidate, passwordHash);
  } catch {
    return false;
  }
}

export async function authenticateCredentials(
  username: string,
  password: string
): Promise<SessionPrincipal | null> {
  const cleanUser = username.trim().toLowerCase();

  for (const cust of loadCustomerRecords()) {
    if (
      cust.username.toLowerCase() === cleanUser ||
      cust.customer_id.toLowerCase() === cleanUser
    ) {
      const ok = await verifyPassword(password, cust.password_hash);
      if (!ok) return null;
      return {
        sub: cust.customer_id,
        role: "customer",
        kind: "customer",
        username: cust.username,
        fullName: cust.full_name,
        email: cust.email,
        customer: toPublicCustomer(cust),
      };
    }
  }

  for (const member of loadStaffRecords()) {
    if (
      member.username.toLowerCase() === cleanUser ||
      member.staff_id.toLowerCase() === cleanUser
    ) {
      const ok = await verifyPassword(password, member.password_hash);
      if (!ok) return null;
      return {
        sub: member.staff_id,
        role: member.role,
        kind: "staff",
        username: member.username,
        fullName: member.full_name,
        title: member.title,
        staff: toPublicStaff(member),
      };
    }
  }

  return null;
}

export function resolvePrincipalBySub(
  sub: string,
  role: UserRole
): SessionPrincipal | null {
  if (role === "customer") {
    const cust = loadCustomerRecords().find((c) => c.customer_id === sub);
    if (!cust) return null;
    return {
      sub: cust.customer_id,
      role: "customer",
      kind: "customer",
      username: cust.username,
      fullName: cust.full_name,
      email: cust.email,
      customer: toPublicCustomer(cust),
    };
  }
  const member = loadStaffRecords().find((s) => s.staff_id === sub);
  if (!member) return null;
  return {
    sub: member.staff_id,
    role: member.role,
    kind: "staff",
    username: member.username,
    fullName: member.full_name,
    title: member.title,
    staff: toPublicStaff(member),
  };
}

export async function signIdentityToken(
  sub: string,
  role: UserRole,
  ttlSeconds = 900,
  sid?: string,
  audience: string = IDENTITY_AUDIENCE
): Promise<string> {
  const privPath = path.join(getSecretsDir(), "web_identity.ed25519");
  const pem = fs.readFileSync(privPath, "utf-8");
  const privateKey = await importPKCS8(pem, "EdDSA");
  const now = Math.floor(Date.now() / 1000);
  const jti = `id_${crypto.randomUUID().replace(/-/g, "").slice(0, 20)}`;
  const sessionId =
    sid || `sid_${crypto.randomUUID().replace(/-/g, "").slice(0, 20)}`;

  return new SignJWT({ role, sid: sessionId })
    .setProtectedHeader({ alg: "EdDSA", typ: "JWT" })
    .setIssuer(IDENTITY_ISSUER)
    .setAudience(audience)
    .setSubject(sub)
    .setJti(jti)
    .setIssuedAt(now)
    .setExpirationTime(now + ttlSeconds)
    .sign(privateKey);
}

export async function verifySessionCookieToken(
  token: string | undefined
): Promise<{ principal: SessionPrincipal; token: string; sid?: string } | null> {
  if (!token) return null;
  try {
    const pubPath = path.join(getSecretsDir(), "web_identity.ed25519.pub");
    const pem = fs.readFileSync(pubPath, "utf-8");
    const publicKey = await importSPKI(pem, "EdDSA");
    const { payload } = await jwtVerify(token, publicKey, {
      issuer: IDENTITY_ISSUER,
      audience: IDENTITY_AUDIENCE,
      algorithms: ["EdDSA"],
    });
    const sub = typeof payload.sub === "string" ? payload.sub : "";
    const role = typeof payload.role === "string" ? (payload.role as UserRole) : null;
    const sid = typeof payload.sid === "string" ? payload.sid : undefined;
    if (!sub || !role) return null;
    const principal = resolvePrincipalBySub(sub, role);
    if (!principal) return null;
    return { principal, token, sid };
  } catch {
    return null;
  }
}

export function getChannelBackendUrl(): string {
  return (
    process.env.FS_CHANNEL_URL ||
    process.env.GATEWAY_URL ||
    "http://localhost:8300"
  ).replace(/\/$/, "");
}

export function getControlPlaneBackendUrl(): string {
  return (
    process.env.FS_CONTROL_PLANE_URL || "http://localhost:8000"
  ).replace(/\/$/, "");
}
