import type {
  AgentCard,
  AuditorCheckReport,
  CatalogApprovedEntry,
  CatalogEntryItem,
  ConsentResponse,
  ConversationTurnResponse,
  ConversationUpdateItem,
  NoticeItem,
  OtpVerifyResponse,
  RequestTimelineResponse,
  SessionInfo,
  StaffApprovalItem,
  StaffCallbackEntry,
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
  const data = (await res.json()) as {
    conversation_id?: string;
    conv_id?: string;
  };
  const id = data.conversation_id || data.conv_id;
  if (!id) throw new Error("Missing conversation_id in channel response");
  return id;
}

export async function sendConversationMessage(
  convId: string,
  message: string
): Promise<ConversationTurnResponse> {
  const res = await fetch(`/api/channel/conversations/${convId}/messages`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      message,
      mode: "chat",
    }),
  });
  if (!res.ok) throw new Error("Chat request failed");
  return res.json();
}

export async function submitServiceForm(
  convId: string,
  skill: string,
  formData: Record<string, unknown>
): Promise<ConversationTurnResponse> {
  const res = await fetch(`/api/channel/conversations/${convId}/messages`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      mode: "form",
      skill,
      form_data: formData,
    }),
  });
  if (!res.ok) throw new Error("Form submission failed");
  return res.json();
}

export async function recordConsent(
  convId: string,
  approvalId: string,
  decision: "approve" | "reject" = "approve",
  valuesHash?: string
): Promise<ConsentResponse> {
  const payload: Record<string, string> = {
    approval_id: approvalId,
    decision,
  };
  if (valuesHash) {
    payload.values_hash = valuesHash;
  }
  const res = await fetch(`/api/channel/conversations/${convId}/consent`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    const err = (await res.json().catch(() => ({}))) as { detail?: string };
    throw new Error(err.detail || "Consent submission failed");
  }
  return res.json();
}

export async function submitOtpCode(
  convId: string,
  approvalId: string,
  code: string
): Promise<OtpVerifyResponse> {
  const res = await fetch(`/api/channel/conversations/${convId}/otp`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ approval_id: approvalId, code }),
  });
  if (!res.ok) {
    const err = (await res.json().catch(() => ({}))) as { detail?: string };
    throw new Error(err.detail || "OTP verification failed");
  }
  return res.json();
}

export async function fetchConversationUpdates(
  convId: string
): Promise<ConversationUpdateItem[]> {
  const res = await fetch(`/api/channel/conversations/${convId}/updates`, {
    cache: "no-store",
  });
  if (!res.ok) return [];
  const data = (await res.json()) as { updates?: ConversationUpdateItem[] };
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
  approvalId: string,
  outcome: "reached" | "voicemail" | "no_answer",
  notes = ""
): Promise<StaffCallbackEntry> {
  const res = await fetch(`/api/staff/queue/${approvalId}/callback`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      outcome,
      notes,
    }),
  });
  if (!res.ok) {
    const err = (await res.json().catch(() => ({}))) as { detail?: string };
    throw new Error(err.detail || "Failed to log call-back");
  }
  return res.json();
}

export async function submitStaffDecision(
  approvalId: string,
  decision: "approve" | "reject",
  reason = ""
): Promise<StaffApprovalItem> {
  const res = await fetch(`/api/staff/queue/${approvalId}/decision`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      decision,
      reason,
    }),
  });
  if (!res.ok) {
    const err = (await res.json().catch(() => ({}))) as {
      detail?: string;
      message?: string;
    };
    throw new Error(err.detail || err.message || "Failed to record staff decision");
  }
  return res.json();
}

export async function fetchCatalogEntries(): Promise<CatalogEntryItem[]> {
  const res = await fetch("/api/staff/catalog", { cache: "no-store" });
  if (!res.ok) throw new Error("Failed to load catalog entries");
  const data = (await res.json()) as { agents?: CatalogEntryItem[] };
  return data.agents ?? [];
}

export async function uploadVendorCard(
  card: Record<string, unknown>
): Promise<CatalogEntryItem> {
  const res = await fetch("/api/staff/catalog/vendor-cards", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ card }),
  });
  if (!res.ok) {
    const err = (await res.json().catch(() => ({}))) as { detail?: string };
    throw new Error(err.detail || "Vendor card upload failed");
  }
  return res.json();
}

export async function reviewCatalogAgent(
  name: string,
  decision: "approve" | "reject",
  dataScopes: Record<string, string[]>,
  cardSha: string
): Promise<CatalogEntryItem> {
  const res = await fetch(`/api/staff/catalog/${name}/review`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      decision,
      data_scopes: dataScopes,
      card_sha: cardSha,
    }),
  });
  if (!res.ok) {
    const err = (await res.json().catch(() => ({}))) as { detail?: string };
    throw new Error(err.detail || "Catalog review failed");
  }
  return res.json();
}

export async function secondApproveCatalogAgent(
  name: string,
  decision: "approve" | "send_back",
  reason = "",
  cardSha = ""
): Promise<CatalogEntryItem> {
  const res = await fetch(`/api/staff/catalog/${name}/second-approval`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ decision, reason, card_sha: cardSha }),
  });
  if (!res.ok) {
    const err = (await res.json().catch(() => ({}))) as { detail?: string };
    throw new Error(err.detail || "Second approval failed");
  }
  return res.json();
}

export async function suspendCatalogAgent(
  name: string,
  reason = "Emergency risk suspension"
): Promise<CatalogEntryItem> {
  const res = await fetch(`/api/staff/catalog/${name}/suspend`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ reason }),
  });
  if (!res.ok) {
    const err = (await res.json().catch(() => ({}))) as { detail?: string };
    throw new Error(err.detail || "Catalog suspension failed");
  }
  return res.json();
}

export async function fetchAuditorCheck(): Promise<AuditorCheckReport> {
  const res = await fetch("/api/staff/records/auditor-check", {
    cache: "no-store",
  });
  if (!res.ok) {
    const err = (await res.json().catch(() => ({}))) as { detail?: string };
    throw new Error(err.detail || "Failed to load auditor check report");
  }
  return res.json();
}

export async function fetchRequestTimeline(
  requestId: string
): Promise<RequestTimelineResponse> {
  const res = await fetch(
    `/api/staff/records/requests/${encodeURIComponent(requestId)}`,
    { cache: "no-store" }
  );
  if (!res.ok) {
    const err = (await res.json().catch(() => ({}))) as { detail?: string };
    throw new Error(err.detail || "Failed to load request audit timeline");
  }
  return res.json();
}
