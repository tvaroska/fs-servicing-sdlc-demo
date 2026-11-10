export type UserRole = "customer" | "ops" | "risk" | "coo" | "auditor";

export interface Address {
  street: string;
  city: string;
  state: string;
  zip?: string;
  zip_code?: string;
  type: string;
}

export interface Account {
  account_id: string;
  type: string;
  balance: number | string;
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
  "x-customer-handle"?: string;
}

export interface InputSchema {
  type: string;
  required?: string[];
  properties: Record<string, SchemaProperty>;
}

const INTERNAL_SCHEMA_FIELDS = new Set([
  "customer_id",
  "confirmed",
  "already_funded",
  "identity",
  "identity_token",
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
  data_scope?: string[];
  modes?: string[];
}

export interface AgentSkill {
  id: string;
  name?: string;
  description?: string;
  tags?: string[];
  extensions?: {
    "ext/servicing/v1"?: ServicingSkillExtension;
    [key: string]: unknown;
  };
}

export interface AgentExtensionEntry {
  uri?: string;
  description?: string;
  required?: boolean;
  params?: {
    display_name?: string;
    owner?: string;
    risk_tier?: "low" | "medium" | "high";
    skills?: Record<string, ServicingSkillExtension>;
    [key: string]: unknown;
  };
}

export interface AgentCard {
  name: string;
  url?: string;
  version: string;
  description: string;
  capabilities?: {
    extensions?: AgentExtensionEntry[];
    [key: string]: unknown;
  };
  skills: AgentSkill[];
  extensions?: {
    display_name?: string;
    risk_level?: string;
    input_schema?: InputSchema;
    [key: string]: unknown;
  };
}

export interface CatalogApprovedEntry {
  name: string;
  kind?: string;
  card: AgentCard;
  card_sha?: string;
  image_digest?: string;
  approved_scopes?: Record<string, string[]>;
  status: string;
}

export interface CompletedStepEntry {
  type: string;
  at?: string;
  by?: string;
  callback?: string;
}

export interface ApprovalCard {
  approval_id: string;
  request_id?: string;
  specialist: string;
  action: string;
  values: Record<string, unknown>;
  values_hash?: string;
  reasons: string[];
  disclosure?: string | null;
  callback_required?: boolean;
  required_steps: string[];
  completed_steps: Array<string | CompletedStepEntry>;
  reused_otp?: boolean;
  status?: string;
  display?: Record<string, unknown>;
}

export function isStepCompleted(
  completed: Array<string | CompletedStepEntry> | undefined,
  step: string
): boolean {
  if (!completed) return false;
  return completed.some((item) =>
    typeof item === "string" ? item === step : item.type === step
  );
}

export interface ConversationTurnResponse {
  status: string;
  response: string;
  approval_card?: ApprovalCard | null;
  receipts?: Array<Record<string, unknown>>;
  request_id?: string | null;
  conversation_id?: string;
  task_id?: string;
}

export interface ConsentResponse {
  conversation_id: string;
  approval: ApprovalCard;
  orchestrator?: ConversationTurnResponse | null;
}

export interface OtpVerifyResponse {
  conversation_id?: string;
  verified: boolean;
  locked?: boolean;
  remaining_attempts: number;
  message?: string;
  approval?: ApprovalCard | null;
  orchestrator?: ConversationTurnResponse | null;
}

export interface ConversationUpdateItem {
  id: number;
  conversation_id: string;
  at: string;
  kind: string;
  payload: ConversationTurnResponse & { message?: string; approval_id?: string };
}

export interface NoticeItem {
  notice_id: string;
  at: string;
  request_id: string;
  customer_id: string;
  channel: "sms" | "mail" | "email";
  destination: string;
  subject: string;
  body: string;
}

export interface StaffCallbackEntry {
  id?: number;
  approval_id?: string;
  staff_id: string;
  outcome: "reached" | "voicemail" | "no_answer";
  notes: string;
  logged_at: string;
  logged_at_epoch?: number;
}

export interface StaffApprovalItem {
  approval_id: string;
  request_id: string;
  conversation_id?: string;
  customer_id: string;
  customer_name?: string;
  customer_phone?: string;
  specialist: string;
  action: string;
  values: Record<string, unknown>;
  reasons: string[];
  disclosure?: string | null;
  callback_required?: boolean;
  required_steps: string[];
  completed_steps: Array<string | CompletedStepEntry>;
  status: string;
  callbacks: StaffCallbackEntry[];
  created_at: string;
}

export interface StaffHandoffItem {
  handoff_id: string;
  request_id: string;
  conversation_id: string;
  customer_id: string;
  customer_name?: string;
  customer_phone?: string;
  tag: string;
  summary: string;
  details: Record<string, unknown>;
  status: string;
  created_at: string;
}

export interface StaffQueueResponse {
  approvals: StaffApprovalItem[];
  handoffs: StaffHandoffItem[];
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

export interface AuditorRequestSummary {
  request_id: string;
  conversation_id: string;
  started_at: string;
  scenario?: string;
  event_count: number;
  model_calls: number;
  outside_calls: number;
  receipts: string[];
  blocked_attempts: number;
  otp_locked: boolean;
  outcome: string;
}

export interface AuditorCheckReport {
  passed: boolean;
  compliance_rate: number;
  total_events: number;
  total_requests: number;
  chain_valid: boolean;
  chain_error?: string | null;
  tampered_seq?: number | null;
  anchors_valid: boolean;
  anchors_checked: number;
  anchor_error?: string | null;
  logs_agree: boolean;
  log_discrepancies: string[];
  missing_approvals_count: number;
  missing_approvals: string[];
  overshared_fields_count: number;
  overshared_calls: string[];
  versions_stamped: boolean;
  unstamped_events_count: number;
  baseline_approvals_count?: number;
  four_eyes_approvals_count?: number;
  blocked_bypasses: number;
  otp_lockouts: number;
  handoffs_opened: number;
  outside_calls_total: number;
  model_calls_per_request: {
    total: number;
    servicing_requests: number;
    zero_call_requests: number;
    min: number;
    max: number;
    mean: number;
    by_request: Record<string, number>;
  };
  recent_requests: AuditorRequestSummary[];
}

export interface AuditEventRow {
  seq: number;
  at: string;
  request_id: string;
  conversation_id: string;
  trace_id: string;
  type: string;
  actor: { kind: string; id: string };
  data: Record<string, unknown>;
  versions: Record<string, unknown>;
  prev_hash: string;
  hash: string;
  sig: string;
}

export interface RequestTimelineResponse {
  request_id: string;
  viewer_role: string;
  events: AuditEventRow[];
  model_calls: Array<Record<string, unknown>>;
  outside_calls: Array<Record<string, unknown>>;
  agent_outbound: Array<Record<string, unknown>>;
  agent_inbound: Array<Record<string, unknown>>;
  notices: NoticeItem[];
}
