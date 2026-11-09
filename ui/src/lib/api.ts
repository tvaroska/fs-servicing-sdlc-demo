import type {
  AgentCard,
  CatalogApprovedEntry,
  ConversationTurnResponse,
  NoticeItem,
  OtpVerifyResponse,
  SessionInfo,
  StaffApprovalItem,
  StaffQueueResponse,
} from "./types";

export async function getSession(): Promise<SessionInfo | null> {
  const res = await fetch("/api/session", { cache: "no-store" });
  if (!res.ok) return null;
  const data = (await res.json()) as {
    authenticated?: boolean;
    session?: SessionInfo | null;
  };
  return data.authenticated && data.session ? data.session : null;
}

export async function login(
  username: string,
  password: string
): Promise<SessionInfo> {
  const res = await fetch("/api/session", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ username, password }),
  });
  if (!res.ok) {
    const data = (await res.json().catch(() => ({}))) as { error?: string };
    throw new Error(data.error || "Login failed");
  }
  const data = (await res.json()) as { session: SessionInfo };
  return data.session;
}

export async function logoutSession(): Promise<void> {
  await fetch("/api/session", { method: "DELETE" });
}

export async function createConversation(): Promise<string> {
  const res = await fetch("/api/channel/conversations", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
  });
  if (!res.ok) throw new Error("Failed to create conversation");
  const data = (await res.json()) as { conv_id: string };
  return data.conv_id;
}

export async function sendConversationMessage(
  convId: string,
  text: string
): Promise<ConversationTurnResponse> {
  const res = await fetch(`/api/channel/conversations/${convId}/messages`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      text,
      input_mode: "chat",
    }),
  });
  if (!res.ok) throw new Error("Chat request failed");
  return res.json();
}

export async function submitServiceForm(
  convId: string,
  skillId: string,
  values: Record<string, unknown>
): Promise<ConversationTurnResponse> {
  const res = await fetch(`/api/channel/conversations/${convId}/messages`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      text: "",
      input_mode: "form",
      skill_id: skillId,
      values,
    }),
  });
  if (!res.ok) throw new Error("Form submission failed");
  return res.json();
}

export async function recordConsent(
  convId: string,
  requestId: string
): Promise<ConversationTurnResponse> {
  const res = await fetch(`/api/channel/conversations/${convId}/consent`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ request_id: requestId }),
  });
  if (!res.ok) {
    const err = (await res.json().catch(() => ({}))) as { detail?: string };
    throw new Error(err.detail || "Consent submission failed");
  }
  const data = (await res.json()) as {
    consented: boolean;
    result: ConversationTurnResponse;
  };
  return data.result;
}

export async function submitOtpCode(
  convId: string,
  requestId: string,
  code: string
): Promise<OtpVerifyResponse> {
  const res = await fetch(`/api/channel/conversations/${convId}/otp`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ request_id: requestId, code }),
  });
  if (!res.ok) {
    const err = (await res.json().catch(() => ({}))) as { detail?: string };
    throw new Error(err.detail || "OTP verification failed");
  }
  return res.json();
}

export async function fetchConversationUpdates(
  convId: string
): Promise<ConversationTurnResponse[]> {
  const res = await fetch(`/api/channel/conversations/${convId}/updates`, {
    cache: "no-store",
  });
  if (!res.ok) return [];
  const data = (await res.json()) as { updates?: ConversationTurnResponse[] };
  return data.updates ?? [];
}

export async function fetchApprovedCatalog(): Promise<CatalogApprovedEntry[]> {
  const res = await fetch("/api/channel/catalog/approved", {
    cache: "no-store",
  });
  if (!res.ok) throw new Error("Failed to fetch approved catalog");
  const data = (await res.json()) as { agents?: CatalogApprovedEntry[] };
  return data.agents ?? [];
}

export async function fetchAgents(): Promise<AgentCard[]> {
  const entries = await fetchApprovedCatalog();
  return entries.map((entry) => entry.card);
}

export async function fetchNotices(): Promise<NoticeItem[]> {
  const res = await fetch("/api/channel/notices", { cache: "no-store" });
  if (!res.ok) return [];
  const data = (await res.json()) as { notices?: NoticeItem[] };
  return data.notices ?? [];
}

export async function fetchStaffQueue(): Promise<StaffQueueResponse> {
  const res = await fetch("/api/staff/queue", { cache: "no-store" });
  if (!res.ok) throw new Error("Failed to load staff queue");
  return res.json();
}

export async function logStaffCallback(
  requestId: string,
  phoneDialed: string,
  outcome: "reached" | "voicemail" | "no_answer",
  notes = ""
): Promise<StaffApprovalItem> {
  const res = await fetch(`/api/staff/approvals/${requestId}/callback`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      phone_dialed: phoneDialed,
      outcome,
      notes,
    }),
  });
  if (!res.ok) {
    const err = (await res.json().catch(() => ({}))) as { detail?: string };
    throw new Error(err.detail || "Failed to log call-back");
  }
  const data = (await res.json()) as { approval: StaffApprovalItem };
  return data.approval;
}

export async function submitStaffDecision(
  requestId: string,
  decision: "approved" | "rejected",
  notes = ""
): Promise<StaffApprovalItem> {
  const res = await fetch(`/api/staff/approvals/${requestId}/staff-decision`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      decision,
      notes,
    }),
  });
  if (!res.ok) {
    const err = (await res.json().catch(() => ({}))) as { detail?: string };
    throw new Error(err.detail || "Failed to record staff decision");
  }
  const data = (await res.json()) as { approval: StaffApprovalItem };
  return data.approval;
}
