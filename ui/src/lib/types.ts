export type UserRole = "customer" | "ops" | "risk" | "coo" | "auditor";

export interface Address {
  street: string;
  city: string;
  state: string;
  zip: string;
  type: string;
}

export interface Account {
  account_id: string;
  type: string;
  balance: number;
  debit_card_token?: string;
}

export interface CardRecord {
  card_id: string;
  type: string;
  last4: string;
  linked_account_id?: string;
  vendor?: string;
  status: string;
}

export interface Customer {
  customer_id: string;
  username: string;
  full_name: string;
  email: string;
  phone: string;
  addresses: Address[];
  accounts: Account[];
  cards?: CardRecord[];
}

export interface StaffMember {
  staff_id: string;
  username: string;
  full_name: string;
  role: "ops" | "risk" | "coo" | "auditor";
  title: string;
}

export interface SessionInfo {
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

export interface SchemaProperty {
  type: string;
  description?: string;
  enum?: string[];
  format?: string;
  pattern?: string;
  minimum?: number;
  default?: unknown;
  "x-internal"?: boolean;
}

export interface InputSchema {
  type: string;
  required?: string[];
  properties: Record<string, SchemaProperty>;
}

const INTERNAL_SCHEMA_FIELDS = new Set([
  "customer_id",
  "confirmed",
  "identity",
  "approval_token",
]);

export function isInternalSchemaField(
  key: string,
  prop?: SchemaProperty
): boolean {
  return INTERNAL_SCHEMA_FIELDS.has(key) || Boolean(prop?.["x-internal"]);
}

export interface ServicingSkillExtension {
  display_name?: string;
  risk_tier?: "low" | "medium" | "high" | "critical";
  disclosure?: string;
  input_schema?: InputSchema;
  approval_steps?: string[];
  data_touched?: string[];
  systems_written?: string[];
  egress_domains?: string[];
}

export interface AgentSkill {
  id: string;
  name?: string;
  description?: string;
  extensions?: {
    "ext/servicing/v1"?: ServicingSkillExtension;
    [key: string]: unknown;
  };
}

export interface AgentCard {
  name: string;
  url: string;
  version: string;
  description: string;
  capabilities?: Record<string, unknown>;
  defaultInputModes?: string[];
  defaultOutputModes?: string[];
  skills: AgentSkill[];
  extensions?: {
    display_name?: string;
    risk_level?: string;
    input_schema?: InputSchema;
    [key: string]: unknown;
  };
  status?: string;
  last_heartbeat?: string;
}

export interface CatalogApprovedEntry {
  agent_id: string;
  card: AgentCard;
  skills: string[];
  egress_domains: string[];
  status: string;
  approved_by?: string[];
}

export interface ApprovalCard {
  request_id: string;
  skill_id: string;
  agent_id: string;
  values: Record<string, unknown>;
  reasons: string[];
  disclosure: string;
  required_steps: string[];
  completed_steps: string[];
  status: string;
}

export interface ConversationTurnResponse {
  status: string;
  response: string;
  approval_card?: ApprovalCard | null;
  receipts?: Array<Record<string, unknown>>;
  request_id?: string | null;
}

export interface OtpVerifyResponse {
  verified: boolean;
  tries_left: number;
  reused_within_window?: boolean;
  result?: ConversationTurnResponse | null;
}

export interface NoticeItem {
  notice_id: string;
  channel: "sms" | "mail";
  to: string;
  text: string;
  created_at: number;
  meta?: Record<string, unknown>;
}

export interface StaffCallbackEntry {
  staff_id: string;
  phone_dialed: string;
  outcome: "reached" | "voicemail" | "no_answer";
  notes: string;
  logged_at: number;
}

export interface StaffApprovalItem {
  request_id: string;
  customer_id: string;
  agent_id: string;
  skill_id: string;
  values: Record<string, unknown>;
  reasons: string[];
  disclosure: string;
  required_steps: string[];
  completed_steps: string[];
  status: string;
  callbacks: StaffCallbackEntry[];
  staff_decision?: {
    staff_id: string;
    decision: string;
    notes: string;
    decided_at: number;
  } | null;
  created_at: number;
  updated_at: number;
}

export interface StaffQueueResponse {
  approvals: StaffApprovalItem[];
  handoffs: Array<Record<string, unknown>>;
  fraud_cases: Array<Record<string, unknown>>;
}

export interface ChatMessage {
  role: "user" | "agent";
  text: string;
  status?: string;
  approval_card?: ApprovalCard | null;
  receipts?: Array<Record<string, unknown>>;
}

export interface CatalogEntryItem {
  name: string;
  kind: "internal" | "vendor";
  status: "pending" | "reviewed" | "approved" | "suspended";
  card: Record<string, unknown>;
  card_sha: string;
  image_digest: string;
  approved_scopes: Record<string, string[]>;
  broad_personal_data: boolean;
  reviewed_by?: string | null;
  second_approved_by?: string | null;
  send_back_reason?: string | null;
  updated_at?: string;
}

