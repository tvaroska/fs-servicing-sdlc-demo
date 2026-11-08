import type { AgentCard, ApprovalForm, Customer } from "./types";

const REGISTRY_URL =
  process.env.NEXT_PUBLIC_REGISTRY_URL || "http://localhost:8000";
const GATEWAY_URL =
  process.env.NEXT_PUBLIC_GATEWAY_URL || "http://localhost:8300";

export async function fetchAgents(): Promise<AgentCard[]> {
  const res = await fetch(`${REGISTRY_URL}/agents?status=available`);
  if (!res.ok) throw new Error("Failed to fetch agents");
  return res.json();
}

export interface ChatResponse {
  response: string;
  task_id: string;
  approval_form?: ApprovalForm;
}

export async function sendChat(
  username: string,
  text: string,
  taskId?: string | null
): Promise<ChatResponse> {
  const res = await fetch(`${GATEWAY_URL}/message`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      text,
      channel: "web",
      channel_user_id: `session_${username}`,
      task_id: taskId || undefined,
    }),
  });
  if (!res.ok) throw new Error("Chat request failed");
  return res.json();
}

export async function submitForm(
  username: string,
  workflowType: string,
  formData: Record<string, unknown>
): Promise<string> {
  const res = await fetch(`${GATEWAY_URL}/message`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      text: "",
      channel: "web",
      channel_user_id: `session_${username}`,
      input_mode: "form",
      workflow_type: workflowType,
      form_data: formData,
    }),
  });
  if (!res.ok) throw new Error("Form submission failed");
  const data = await res.json();
  return data.response;
}

export async function login(
  username: string,
  password: string
): Promise<Customer> {
  const res = await fetch("/api/auth/login", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ username, password }),
  });
  if (!res.ok) {
    const data = await res.json();
    throw new Error(data.error || "Login failed");
  }
  return res.json();
}
