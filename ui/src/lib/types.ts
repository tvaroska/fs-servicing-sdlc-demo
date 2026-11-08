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
}

export interface Customer {
  customer_id: string;
  username: string;
  full_name: string;
  email: string;
  phone: string;
  addresses: Address[];
  accounts: Account[];
}

export interface AgentCard {
  name: string;
  url: string;
  version: string;
  description: string;
  capabilities: Record<string, unknown>;
  defaultInputModes: string[];
  defaultOutputModes: string[];
  skills: Array<Record<string, unknown>>;
  extensions: {
    display_name?: string;
    risk_level?: string;
    input_schema?: InputSchema;
  };
  status: string;
  last_heartbeat: string;
}

export interface InputSchema {
  type: string;
  required?: string[];
  properties: Record<string, SchemaProperty>;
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

const INTERNAL_SCHEMA_FIELDS = new Set(["customer_id", "confirmed"]);

export function isInternalSchemaField(
  key: string,
  prop?: SchemaProperty
): boolean {
  return INTERNAL_SCHEMA_FIELDS.has(key) || Boolean(prop?.["x-internal"]);
}

export interface ApprovalForm {
  workflow_type: string;
  agent_name: string;
  extracted_data: Record<string, unknown>;
  input_schema: InputSchema;
}

export interface ChatMessage {
  role: "user" | "agent";
  text: string;
  approval_form?: ApprovalForm;
}
