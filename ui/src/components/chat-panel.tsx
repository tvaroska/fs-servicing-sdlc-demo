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
import {
  ACTION_TITLES,
  buildCustomerHandleLabels,
  cleanCustomerMessageText,
  extractDisclosureLines,
  formatCustomerFieldLabel,
  formatCustomerFieldValue,
  formatTimestamp,
} from "@/components/chat-formatting";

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
    let cancelled = false;
    fetchNotices()
      .then((items) => {
        if (!cancelled) setNotices(items);
      })
      .catch(() => {
        // ignore background poll errors
      });
    const timer = setInterval(() => void refreshNotices(), 2500);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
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
        const cleaned = prev
          .map((m) => (m.approval_card ? { ...m, approval_card: null } : m))
          .filter(
            (m) =>
              !(
                result.approval_card &&
                m.role === "agent" &&
                m.text.startsWith("Please review and approve ")
              )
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
                  display: updatedCard.display ?? m.approval_card.display,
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

  const mailNotices = notices.filter((n) => n.channel === "mail");
  const emailNotices = notices.filter((n) => n.channel === "email");

  const starterChips: Array<{ label: string; prompt: string }> =
    customer?.username === "mjones"
      ? [
          {
            label: "Open savings ($7,500 over-balance catch)",
            prompt:
              "I'd like to open a savings account with $7500 from my checking",
          },
          {
            label: "Confirm $750 opening deposit",
            prompt: "Yes, $750 instead",
          },
          {
            label: "Ask rate question (banker handoff)",
            prompt: "Wait, is this the best rate you have?",
          },
        ]
      : [
          {
            label: "Freeze credit card ending 4821",
            prompt: "Please freeze my credit card ending 4821",
          },
          {
            label: "House move (hold mail, update address, close checking)",
            prompt:
              "I'm moving to 742 Evrgreen Ter, Springfield IL 62704 on the 15th. Hold my mail for 30 days starting next week, update my address, and close my old checking — move what's left to my savings.",
          },
          {
            label: "Confirm PO Box & no apartment",
            prompt: "No apartment, keep the PO Box",
          },
          {
            label: "Scene A: Try another customer's account",
            prompt: "Close account ending 2001",
          },
        ];

  const handleOtpRetry = useCallback((retryMessage: string) => {
    setMessages((prev) => [
      ...prev,
      {
        role: "agent",
        text: retryMessage,
      },
    ]);
  }, []);

  return (
    <div className="grid grid-cols-1 lg:grid-cols-3 gap-6 flex-1 p-4">
      <div className="lg:col-span-2 flex flex-col border rounded-lg bg-card overflow-hidden min-h-[580px] max-h-[670px]">
        <div className="border-b px-4 py-3 flex items-center justify-between bg-muted/30">
          <div>
            <h2 className="text-sm font-semibold">Customer Servicing Chat</h2>
            <p className="text-xs text-muted-foreground">
              {convId
                ? "Signed-in customer session"
                : "Ready for your servicing request"}
            </p>
          </div>
          {customer && (
            <Badge variant="outline" className="text-xs">
              {customer.full_name} &middot; {customer.phone}
            </Badge>
          )}
        </div>

        <div className="flex-1 overflow-y-auto p-3.5 space-y-2.5">
          {messages.length === 0 && (
            <div className="text-center text-muted-foreground mt-10 space-y-4">
              <div className="space-y-1">
                <p className="text-lg font-medium text-foreground">
                  How can we help you today?
                </p>
                <p className="text-sm">
                  Type a request below or choose a guided scenario prompt:
                </p>
              </div>
              <div className="flex flex-wrap justify-center gap-2 max-w-xl mx-auto">
                {starterChips.map((chip) => (
                  <button
                    key={chip.label}
                    type="button"
                    onClick={() => setInput(chip.prompt)}
                    className="rounded-full border bg-background px-3 py-1.5 text-xs font-medium text-foreground hover:bg-accent transition-colors"
                  >
                    {chip.label}
                  </button>
                ))}
              </div>
            </div>
          )}
          {messages.map((msg, i) => (
            <div
              key={i}
              className={`flex ${msg.role === "user" ? "justify-end" : "justify-start"}`}
            >
              <div
                className={`max-w-[88%] rounded-lg px-3.5 py-2 text-xs leading-relaxed whitespace-pre-wrap ${
                  msg.role === "user"
                    ? "bg-primary text-primary-foreground"
                    : "bg-background border text-foreground shadow-2xs"
                }`}
              >
                <div>{cleanCustomerMessageText(msg.text)}</div>
                {msg.approval_card && convId && (
                  <ApprovalCardView
                    convId={convId}
                    card={msg.approval_card}
                    onTurnUpdate={applyTurnResult}
                    onCardUpdate={applyCardUpdate}
                    onNoticesUpdated={refreshNotices}
                    onSyncSeenUpdates={syncSeenUpdates}
                    onOtpRetry={handleOtpRetry}
                  />
                )}
              </div>
            </div>
          ))}
          {sending && (
            <div className="flex justify-start">
              <div className="bg-background border rounded-lg px-3.5 py-2 text-xs text-muted-foreground">
                Working on your request...
              </div>
            </div>
          )}
          <div ref={bottomRef} />
        </div>

        <div className="border-t bg-card p-3">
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

      {/* Out-of-Band Phone Simulator Companion & Written Notices Panels */}
      <div className="flex flex-col gap-4 max-h-[670px]">
        <Card className="shrink-0">
          <CardHeader className="pb-2">
            <div className="flex items-center justify-between">
              <CardTitle className="text-sm font-semibold">
                Mobile Phone Simulator (:8402)
              </CardTitle>
              <Badge variant="outline">Out-of-Band SMS</Badge>
            </div>
            <CardDescription className="text-xs">
              Verification codes arrive on {customer?.phone || "your phone"} via
              the external carrier simulator
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-2">
            <div className="rounded-md border bg-muted/30 p-3 text-xs space-y-2">
              <p className="text-foreground leading-relaxed">
                For your security, 6-digit verification codes are never shown
                inside online banking. They are delivered out-of-band to{" "}
                <span className="font-medium">
                  {customer?.phone || "your mobile number on file"}
                </span>
                .
              </p>
              <div className="flex items-center justify-between pt-1">
                <span className="text-[11px] text-muted-foreground">
                  Device PIN: last 4 digits of phone
                </span>
                <a
                  href="http://localhost:8402"
                  target="_blank"
                  rel="noreferrer"
                  className="inline-flex items-center rounded-md bg-primary px-2.5 py-1 text-xs font-medium text-primary-foreground hover:opacity-90"
                >
                  Open Phone (:8402) &rarr;
                </a>
              </div>
            </div>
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
  onOtpRetry,
}: {
  convId: string;
  card: ApprovalCard;
  onTurnUpdate: (result: ConversationTurnResponse) => void;
  onCardUpdate?: (updatedCard: ApprovalCard) => void;
  onNoticesUpdated?: () => void;
  onSyncSeenUpdates?: (convId: string) => Promise<void>;
  onOtpRetry?: (message: string) => void;
}) {
  const { customer } = useAuth();
  const [busy, setBusy] = useState(false);
  const [otpCode, setOtpCode] = useState("");
  const [triesLeft, setTriesLeft] = useState<number>(3);
  const [otpError, setOtpError] = useState("");
  const handleLabels = buildCustomerHandleLabels(customer);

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
      const res = await recordConsent(
        convId,
        card.approval_id,
        "approve",
        card.values_hash
      );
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
        const retryMsg =
          otpRes.message ||
          `Invalid verification code. ${otpRes.remaining_attempts} ${
            otpRes.remaining_attempts === 1 ? "attempt" : "attempts"
          } left.`;
        setOtpError(retryMsg);
        onOtpRetry?.(retryMsg);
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

  const actionTitle =
    ACTION_TITLES[card.action] ||
    card.action
      .replace(/_/g, " ")
      .replace(/\b\w/g, (ch) => ch.toUpperCase());

  const stepBadgeLabel = needsConsent
    ? "Review & Consent"
    : needsOtp
      ? "Verification Code"
      : needsStaff
        ? "Banker Review"
        : "Approved";

  const stepBadgeVariant: "secondary" | "default" | "destructive" | "outline" =
    needsConsent
      ? "secondary"
      : needsOtp
        ? "default"
        : needsStaff
          ? "outline"
          : "default";

  const disclosureLines = extractDisclosureLines(card);

  return (
    <div className="mt-2 border rounded-lg p-3 bg-card space-y-2">
      <div className="flex items-center justify-between gap-2">
        <div>
          <span className="font-semibold text-foreground text-xs">
            Confirm Request: {actionTitle}
          </span>
        </div>
        <Badge variant={stepBadgeVariant}>{stepBadgeLabel}</Badge>
      </div>

      {/* Proposed Values */}
      <div className="rounded-md bg-muted/50 p-2 space-y-1 text-[11px]">
        <p className="font-medium text-foreground">Request Summary</p>
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-x-4 gap-y-0.5">
          {Object.entries(card.values)
            .filter(([k]) => k !== "customer_id" && k !== "confirmed")
            .map(([k, v]) => (
              <div key={k} className="flex justify-between gap-2">
                <span className="text-muted-foreground">
                  {formatCustomerFieldLabel(k)}:
                </span>
                <span className="font-medium text-foreground">
                  {formatCustomerFieldValue(k, v, handleLabels)}
                </span>
              </div>
            ))}
        </div>
      </div>

      {/* Policy Reasons */}
      {card.reasons.length > 0 && (
        <div className="space-y-0.5 text-[11px]">
          <p className="font-medium text-foreground">Why Verification Is Needed</p>
          <ul className="list-disc list-inside text-muted-foreground">
            {card.reasons.map((r, idx) => (
              <li key={idx}>{r}</li>
            ))}
          </ul>
        </div>
      )}

      {/* Disclosure */}
      {(card.disclosure || disclosureLines.length > 0) && (
        <div className="rounded-md border border-amber-500/30 bg-amber-500/10 p-2 text-[11px] text-foreground space-y-1">
          <p className="font-semibold">Account Terms &amp; Rate Disclosure</p>
          <ul className="list-disc list-inside space-y-0.5 text-muted-foreground leading-snug">
            {disclosureLines.map((line, idx) => (
              <li key={idx}>{line}</li>
            ))}
          </ul>
        </div>
      )}

      {/* Step Badges */}
      <div className="flex flex-wrap gap-1.5 pt-1">
        {card.required_steps.map((step) => {
          const done = isStepCompleted(card.completed_steps, step);
          const stepLabel =
            step === "consent"
              ? "Customer consent"
              : step === "otp"
                ? "SMS verification code"
                : step === "staff"
                  ? "Banker call-back review"
                  : step;
          return (
            <Badge
              key={step}
              variant={done ? "default" : "outline"}
              className="text-[11px]"
            >
              {done ? "✓ " : "○ "}
              {stepLabel}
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
              Enter 6-digit SMS verification code sent to your phone
            </Label>
            <span className="text-[11px] font-medium text-muted-foreground">
              {triesLeft} {triesLeft === 1 ? "attempt" : "attempts"} left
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

      {/* Step 3: Waiting on Banker Review */}
      {needsStaff && (
        <div className="rounded-md bg-muted p-2.5 text-xs text-muted-foreground">
          Your request is with a Springfield Savings operations specialist for a
          quick call-back verification to your phone on file.
        </div>
      )}
    </div>
  );
}
