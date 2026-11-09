"use client";

import { useState, useRef, useEffect, useCallback } from "react";
import { useAuth } from "@/lib/auth-context";
import {
  createConversation,
  fetchConversationUpdates,
  fetchNotices,
  recordConsent,
  sendConversationMessage,
  submitOtpCode,
} from "@/lib/api";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Badge } from "@/components/ui/badge";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import {
  isStepCompleted,
  type ApprovalCard,
  type ChatMessage,
  type ConversationTurnResponse,
  type NoticeItem,
} from "@/lib/types";

function formatTimestamp(isoOrEpoch: string | number): string {
  const d =
    typeof isoOrEpoch === "number"
      ? new Date(isoOrEpoch * 1000)
      : new Date(isoOrEpoch);
  if (Number.isNaN(d.getTime())) return String(isoOrEpoch);
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

export function ChatPanel() {
  const { customer } = useAuth();
  const [convId, setConvId] = useState<string | null>(null);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [input, setInput] = useState("");
  const [sending, setSending] = useState(false);
  const [notices, setNotices] = useState<NoticeItem[]>([]);
  const bottomRef = useRef<HTMLDivElement>(null);
  const seenUpdateIdsRef = useRef<Set<number>>(new Set());

  const refreshNotices = useCallback(async () => {
    try {
      const items = await fetchNotices();
      setNotices(items);
    } catch {
      // ignore background poll errors
    }
  }, []);

  const syncSeenUpdates = useCallback(async (activeConvId: string) => {
    try {
      const updates = await fetchConversationUpdates(activeConvId);
      for (const u of updates) {
        seenUpdateIdsRef.current.add(u.id);
      }
    } catch {
      // ignore transient errors
    }
  }, []);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages]);

  useEffect(() => {
    if (!customer) return;
    void refreshNotices();
    const timer = setInterval(() => void refreshNotices(), 2500);
    return () => clearInterval(timer);
  }, [customer, refreshNotices]);

  async function ensureConversation(): Promise<string> {
    if (convId) return convId;
    const created = await createConversation();
    setConvId(created);
    return created;
  }

  const applyTurnResult = useCallback(
    (result: ConversationTurnResponse) => {
      setMessages((prev) => {
        const cleaned = prev.map((m) =>
          m.approval_card ? { ...m, approval_card: null } : m
        );
        return [
          ...cleaned,
          {
            role: "agent",
            text: result.response,
            status: result.status,
            approval_card:
              result.status === "completed" || result.status === "failed"
                ? null
                : result.approval_card ?? null,
            receipts: result.receipts,
          },
        ];
      });
      void refreshNotices();
    },
    [refreshNotices]
  );

  const applyCardUpdate = useCallback(
    (updatedCard: ApprovalCard) => {
      setMessages((prev) =>
        prev.map((m) =>
          m.approval_card &&
          m.approval_card.approval_id === updatedCard.approval_id
            ? {
                ...m,
                approval_card: {
                  ...m.approval_card,
                  ...updatedCard,
                },
              }
            : m
        )
      );
      void refreshNotices();
    },
    [refreshNotices]
  );

  const hasPendingStaffApproval = messages.some(
    (m) =>
      m.approval_card &&
      m.approval_card.required_steps.includes("staff") &&
      !isStepCompleted(m.approval_card.completed_steps, "staff")
  );

  useEffect(() => {
    if (!convId || !hasPendingStaffApproval) return;
    const interval = setInterval(async () => {
      try {
        const updates = await fetchConversationUpdates(convId);
        for (const update of updates) {
          if (seenUpdateIdsRef.current.has(update.id)) continue;
          seenUpdateIdsRef.current.add(update.id);
          if (update.kind === "approval_executed" && update.payload.response) {
            applyTurnResult(update.payload);
          } else if (update.kind === "approval_locked" && update.payload.message) {
            applyTurnResult({
              status: "failed",
              response: update.payload.message,
            });
          }
        }
      } catch {
        // ignore transient poll errors
      }
    }, 2000);
    return () => clearInterval(interval);
  }, [convId, hasPendingStaffApproval, applyTurnResult]);

  async function handleSend(e: React.FormEvent) {
    e.preventDefault();
    if (!input.trim() || !customer || sending) return;

    const text = input.trim();
    setInput("");
    setMessages((prev) => [...prev, { role: "user", text }]);
    setSending(true);

    try {
      const activeConvId = await ensureConversation();
      const result = await sendConversationMessage(activeConvId, text);
      await syncSeenUpdates(activeConvId);
      applyTurnResult(result);
    } catch {
      setMessages((prev) => [
        ...prev,
        {
          role: "agent",
          text: "Sorry, something went wrong. Please try again.",
        },
      ]);
    } finally {
      setSending(false);
    }
  }

  const smsNotices = notices.filter((n) => n.channel === "sms");
  const mailNotices = notices.filter((n) => n.channel === "mail");
  const emailNotices = notices.filter((n) => n.channel === "email");

  return (
    <div className="grid grid-cols-1 lg:grid-cols-3 gap-6 flex-1 p-4">
      <div className="lg:col-span-2 flex flex-col border rounded-lg bg-card overflow-hidden min-h-[600px]">
        <div className="border-b px-4 py-3 flex items-center justify-between bg-muted/30">
          <div>
            <h2 className="text-sm font-semibold">Customer Servicing Chat</h2>
            <p className="text-xs text-muted-foreground">
              {convId ? `Session ${convId}` : "Ready for your servicing request"}
            </p>
          </div>
          {customer && (
            <Badge variant="outline" className="text-xs">
              {customer.full_name} &middot; {customer.phone}
            </Badge>
          )}
        </div>

        <div className="flex-1 overflow-y-auto p-4 space-y-4">
          {messages.length === 0 && (
            <div className="text-center text-muted-foreground mt-16 space-y-2">
              <p className="text-lg font-medium text-foreground">
                How can we help you today?
              </p>
              <p className="text-sm">
                Try: &quot;Please freeze my credit card ending 4821&quot;,
                &quot;I&apos;m moving to 742 Evrgreen Ter on the 15th. Hold my
                mail until then, and close my checking&quot;, or &quot;Open a
                savings account&quot;
              </p>
            </div>
          )}
          {messages.map((msg, i) => (
            <div
              key={i}
              className={`flex ${msg.role === "user" ? "justify-end" : "justify-start"}`}
            >
              <div
                className={`max-w-[85%] rounded-lg px-4 py-3 text-sm whitespace-pre-wrap ${
                  msg.role === "user"
                    ? "bg-primary text-primary-foreground"
                    : "bg-background border text-foreground shadow-2xs"
                }`}
              >
                <div>{msg.text}</div>
                {msg.approval_card && convId && (
                  <ApprovalCardView
                    convId={convId}
                    card={msg.approval_card}
                    onTurnUpdate={applyTurnResult}
                    onCardUpdate={applyCardUpdate}
                    onNoticesUpdated={refreshNotices}
                    onSyncSeenUpdates={syncSeenUpdates}
                  />
                )}
              </div>
            </div>
          ))}
          {sending && (
            <div className="flex justify-start">
              <div className="bg-background border rounded-lg px-4 py-2.5 text-sm text-muted-foreground">
                Working on your request...
              </div>
            </div>
          )}
          <div ref={bottomRef} />
        </div>

        <div className="border-t bg-card p-4">
          <form onSubmit={handleSend} className="flex gap-2">
            <Input
              value={input}
              onChange={(e) => setInput(e.target.value)}
              placeholder="Type your servicing request..."
              disabled={sending}
              className="flex-1 bg-background"
            />
            <Button type="submit" disabled={sending || !input.trim()}>
              Send
            </Button>
          </form>
        </div>
      </div>

      {/* Simulated Phone & Written Notices Panels */}
      <div className="flex flex-col gap-4">
        <Card className="flex-1 flex flex-col">
          <CardHeader className="pb-2">
            <div className="flex items-center justify-between">
              <CardTitle className="text-sm font-semibold">
                Phone Panel (SMS / OTP)
              </CardTitle>
              <Badge variant="secondary">{smsNotices.length}</Badge>
            </div>
            <CardDescription className="text-xs">
              Simulated text messages sent to {customer?.phone || "your phone"}
            </CardDescription>
          </CardHeader>
          <CardContent className="flex-1 overflow-y-auto space-y-2 max-h-64">
            {smsNotices.length === 0 ? (
              <p className="text-xs text-muted-foreground italic">
                No SMS messages yet. Verification codes and alerts appear here.
              </p>
            ) : (
              smsNotices
                .slice()
                .reverse()
                .map((item) => (
                  <div
                    key={item.notice_id}
                    className="rounded-md border bg-muted/40 p-2.5 text-xs space-y-1"
                  >
                    <div className="flex items-center justify-between text-[11px] text-muted-foreground">
                      <span>To: {item.destination}</span>
                      <span>{formatTimestamp(item.at)}</span>
                    </div>
                    <p className="font-mono text-foreground">{item.body}</p>
                  </div>
                ))
            )}
          </CardContent>
        </Card>

        <Card className="flex-1 flex flex-col">
          <CardHeader className="pb-2">
            <div className="flex items-center justify-between">
              <CardTitle className="text-sm font-semibold">
                Mail &amp; Email Notices
              </CardTitle>
              <Badge variant="secondary">
                {mailNotices.length + emailNotices.length}
              </Badge>
            </div>
            <CardDescription className="text-xs">
              Dual-address confirmation letters &amp; security alerts
            </CardDescription>
          </CardHeader>
          <CardContent className="flex-1 overflow-y-auto space-y-2 max-h-64">
            {mailNotices.length === 0 && emailNotices.length === 0 ? (
              <p className="text-xs text-muted-foreground italic">
                No written mail or email notices queued yet.
              </p>
            ) : (
              [...mailNotices, ...emailNotices]
                .slice()
                .reverse()
                .map((item) => (
                  <div
                    key={item.notice_id}
                    className="rounded-md border bg-muted/40 p-2.5 text-xs space-y-1"
                  >
                    <div className="flex items-center justify-between text-[11px] text-muted-foreground">
                      <span
                        className="truncate max-w-[180px]"
                        title={item.destination}
                      >
                        [{item.channel.toUpperCase()}] {item.destination}
                      </span>
                      <span>{formatTimestamp(item.at)}</span>
                    </div>
                    <p className="font-medium text-foreground">{item.subject}</p>
                    <p className="text-muted-foreground">{item.body}</p>
                  </div>
                ))
            )}
          </CardContent>
        </Card>
      </div>
    </div>
  );
}

export function ApprovalCardView({
  convId,
  card,
  onTurnUpdate,
  onCardUpdate,
  onNoticesUpdated,
  onSyncSeenUpdates,
}: {
  convId: string;
  card: ApprovalCard;
  onTurnUpdate: (result: ConversationTurnResponse) => void;
  onCardUpdate?: (updatedCard: ApprovalCard) => void;
  onNoticesUpdated?: () => void;
  onSyncSeenUpdates?: (convId: string) => Promise<void>;
}) {
  const [busy, setBusy] = useState(false);
  const [otpCode, setOtpCode] = useState("");
  const [triesLeft, setTriesLeft] = useState<number>(3);
  const [otpError, setOtpError] = useState("");

  const needsConsent =
    card.required_steps.includes("consent") &&
    !isStepCompleted(card.completed_steps, "consent");
  const needsOtp =
    card.required_steps.includes("otp") &&
    !isStepCompleted(card.completed_steps, "otp") &&
    !needsConsent;
  const needsStaff =
    card.required_steps.includes("staff") &&
    !isStepCompleted(card.completed_steps, "staff") &&
    !needsConsent &&
    !needsOtp;

  async function handleConsent() {
    setBusy(true);
    setOtpError("");
    try {
      const res = await recordConsent(convId, card.approval_id, "approve");
      onNoticesUpdated?.();
      if (res.orchestrator) {
        await onSyncSeenUpdates?.(convId);
        onTurnUpdate(res.orchestrator);
      } else if (res.approval) {
        onCardUpdate?.({
          ...card,
          ...res.approval,
        });
      }
    } catch (err) {
      setOtpError(err instanceof Error ? err.message : "Consent failed");
    } finally {
      setBusy(false);
    }
  }

  async function handleVerifyOtp(e: React.FormEvent) {
    e.preventDefault();
    if (!otpCode.trim() || busy) return;
    setBusy(true);
    setOtpError("");
    try {
      const otpRes = await submitOtpCode(
        convId,
        card.approval_id,
        otpCode.trim()
      );
      setTriesLeft(otpRes.remaining_attempts);
      onNoticesUpdated?.();
      if (!otpRes.verified) {
        if (otpRes.locked) {
          await onSyncSeenUpdates?.(convId);
          onTurnUpdate({
            status: "failed",
            response:
              otpRes.message ||
              "Verification locked after 3 failed attempts. A specialist has been notified.",
          });
          return;
        }
        setOtpError(
          otpRes.message ||
            `Invalid verification code. ${otpRes.remaining_attempts} ${
              otpRes.remaining_attempts === 1 ? "attempt" : "attempts"
            } left.`
        );
      } else if (otpRes.orchestrator) {
        setOtpCode("");
        await onSyncSeenUpdates?.(convId);
        onTurnUpdate(otpRes.orchestrator);
      } else if (otpRes.approval) {
        setOtpCode("");
        onCardUpdate?.({
          ...card,
          ...otpRes.approval,
        });
      }
    } catch (err) {
      setOtpError(err instanceof Error ? err.message : "OTP check failed");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="mt-3 border rounded-lg p-4 bg-card space-y-3">
      <div className="flex items-center justify-between gap-2">
        <div>
          <span className="font-semibold text-foreground text-sm">
            Approval Required: {card.action}
          </span>
          <p className="text-[11px] text-muted-foreground font-mono">
            {card.approval_id}
            {card.request_id ? ` · ${card.request_id}` : ""}
          </p>
        </div>
        <Badge variant="destructive">Step-Up Verification</Badge>
      </div>

      {/* Proposed Values */}
      <div className="rounded-md bg-muted/50 p-2.5 space-y-1 text-xs">
        <p className="font-medium text-foreground">Proposed Changes</p>
        {Object.entries(card.values).map(([k, v]) => (
          <div key={k} className="flex justify-between gap-2">
            <span className="text-muted-foreground">{k}:</span>
            <span className="font-mono text-foreground">{String(v)}</span>
          </div>
        ))}
      </div>

      {/* Policy Reasons */}
      {card.reasons.length > 0 && (
        <div className="space-y-1 text-xs">
          <p className="font-medium text-foreground">Why Approval Is Needed</p>
          <ul className="list-disc list-inside text-muted-foreground space-y-0.5">
            {card.reasons.map((r, idx) => (
              <li key={idx}>{r}</li>
            ))}
          </ul>
        </div>
      )}

      {/* Disclosure */}
      {card.disclosure && (
        <div className="rounded-md border border-amber-500/30 bg-amber-500/10 p-2.5 text-xs text-foreground">
          <span className="font-medium">Disclosure: </span>
          {card.disclosure}
        </div>
      )}

      {/* Step Badges */}
      <div className="flex flex-wrap gap-1.5 pt-1">
        {card.required_steps.map((step) => {
          const done = isStepCompleted(card.completed_steps, step);
          return (
            <Badge
              key={step}
              variant={done ? "default" : "outline"}
              className="text-[11px]"
            >
              {done ? "✓ " : "○ "}
              {step === "staff" ? "staff review" : step}
            </Badge>
          );
        })}
      </div>

      {otpError && <p className="text-xs text-destructive">{otpError}</p>}

      {/* Step 1: Customer Consent */}
      {needsConsent && (
        <div className="pt-1">
          <Button
            size="sm"
            onClick={() => void handleConsent()}
            disabled={busy}
            className="w-full"
          >
            {busy ? "Recording consent..." : "I Review & Consent to This Change"}
          </Button>
        </div>
      )}

      {/* Step 2: SMS OTP Code Entry */}
      {needsOtp && (
        <form onSubmit={handleVerifyOtp} className="space-y-2 pt-1">
          <div className="flex items-center justify-between">
            <Label htmlFor={`otp-${card.approval_id}`} className="text-xs">
              Enter 6-digit SMS verification code (see Phone Panel)
            </Label>
            <span className="text-[11px] font-medium text-muted-foreground">
              {triesLeft} {triesLeft === 1 ? "attempt" : "attempts"} left (10-min
              reuse window)
            </span>
          </div>
          <div className="flex gap-2">
            <Input
              id={`otp-${card.approval_id}`}
              value={otpCode}
              onChange={(e) => setOtpCode(e.target.value)}
              placeholder="6-digit code"
              maxLength={6}
              disabled={busy || triesLeft <= 0}
              className="h-8 text-xs font-mono bg-background"
            />
            <Button
              type="submit"
              size="sm"
              disabled={busy || !otpCode.trim() || triesLeft <= 0}
            >
              {busy ? "Verifying..." : "Verify Code"}
            </Button>
          </div>
        </form>
      )}

      {/* Step 3: Waiting on Priya's Queue */}
      {needsStaff && (
        <div className="rounded-md bg-muted p-2.5 text-xs text-muted-foreground">
          Waiting for Operations Staff review &amp; call-back verification in{" "}
          <span className="font-medium text-foreground">Priya&apos;s Queue</span>{" "}
          (sign in as <code className="font-mono">priya</code> in another tab or
          switch user to approve).
        </div>
      )}
    </div>
  );
}
