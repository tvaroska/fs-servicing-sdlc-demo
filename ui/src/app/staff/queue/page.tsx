"use client";

import { useCallback, useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { useAuth } from "@/lib/auth-context";
import {
  fetchStaffQueue,
  logStaffCallback,
  submitStaffDecision,
} from "@/lib/api";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Separator } from "@/components/ui/separator";
import type { StaffApprovalItem, StaffQueueResponse } from "@/lib/types";

export default function StaffQueuePage() {
  const { session } = useAuth();
  const router = useRouter();
  const [queue, setQueue] = useState<StaffQueueResponse>({
    approvals: [],
    handoffs: [],
    fraud_cases: [],
  });
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  const loadQueue = useCallback(async () => {
    try {
      const data = await fetchStaffQueue();
      setQueue(data);
      setError("");
    } catch (err) {
      setError(
        err instanceof Error ? err.message : "Failed to load staff queue"
      );
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!session) {
      router.push("/login");
      return;
    }
    if (session.kind !== "staff") {
      router.push("/");
      return;
    }
    void loadQueue();
    const timer = setInterval(loadQueue, 3000);
    return () => clearInterval(timer);
  }, [session, router, loadQueue]);

  if (!session || session.kind !== "staff") return null;

  return (
    <main className="flex-1 max-w-5xl mx-auto w-full p-6 space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-xl font-semibold">
            Operations &amp; Risk Queue (Priya&apos;s Queue)
          </h1>
          <p className="text-sm text-muted-foreground">
            Step-up approvals requiring phone call-back verification, handoffs,
            and fraud cases
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Button
            variant="outline"
            size="sm"
            onClick={() => router.push("/staff/catalog")}
          >
            Agent Catalog
          </Button>
          <Button variant="outline" size="sm" onClick={() => void loadQueue()}>
            Refresh Queue
          </Button>
        </div>
      </div>

      <Separator />

      {error && <p className="text-sm text-destructive">{error}</p>}
      {loading ? (
        <p className="text-sm text-muted-foreground">Loading queue...</p>
      ) : (
        <div className="space-y-6">
          <section className="space-y-4">
            <div className="flex items-center gap-2">
              <h2 className="text-base font-semibold">
                Pending Staff Approvals
              </h2>
              <Badge variant="secondary">{queue.approvals.length}</Badge>
            </div>
            {queue.approvals.length === 0 ? (
              <Card>
                <CardContent className="p-6 text-sm text-muted-foreground">
                  No pending staff approval requests right now.
                </CardContent>
              </Card>
            ) : (
              queue.approvals.map((item) => (
                <StaffApprovalCard
                  key={item.request_id}
                  item={item}
                  onUpdated={loadQueue}
                />
              ))
            )}
          </section>

          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <Card>
              <CardHeader className="pb-2">
                <div className="flex items-center justify-between">
                  <CardTitle className="text-sm font-semibold">
                    Customer Handoffs
                  </CardTitle>
                  <Badge variant="outline">{queue.handoffs.length}</Badge>
                </div>
                <CardDescription className="text-xs">
                  Escalated conversations &amp; retention transfers
                </CardDescription>
              </CardHeader>
              <CardContent className="space-y-2 text-xs">
                {queue.handoffs.length === 0 ? (
                  <p className="text-muted-foreground italic">
                    No active handoffs.
                  </p>
                ) : (
                  queue.handoffs.map((h, i) => (
                    <div
                      key={i}
                      className="rounded border p-2.5 bg-muted/40 space-y-1"
                    >
                      <p className="font-medium">
                        Customer: {String(h.customer_id ?? "unknown")}
                      </p>
                      <p className="text-muted-foreground">
                        Reason: {String(h.reason ?? "")}
                      </p>
                    </div>
                  ))
                )}
              </CardContent>
            </Card>

            <Card>
              <CardHeader className="pb-2">
                <div className="flex items-center justify-between">
                  <CardTitle className="text-sm font-semibold">
                    Fraud &amp; Risk Cases
                  </CardTitle>
                  <Badge variant="outline">{queue.fraud_cases.length}</Badge>
                </div>
                <CardDescription className="text-xs">
                  Flagged anomalies for risk review
                </CardDescription>
              </CardHeader>
              <CardContent className="space-y-2 text-xs">
                {queue.fraud_cases.length === 0 ? (
                  <p className="text-muted-foreground italic">
                    No open fraud cases.
                  </p>
                ) : (
                  queue.fraud_cases.map((f, i) => (
                    <div
                      key={i}
                      className="rounded border p-2.5 bg-muted/40 space-y-1"
                    >
                      <p className="font-medium">
                        Customer: {String(f.customer_id ?? "unknown")}
                      </p>
                      <p className="text-muted-foreground">
                        Summary: {String(f.summary ?? "")}
                      </p>
                    </div>
                  ))
                )}
              </CardContent>
            </Card>
          </div>
        </div>
      )}
    </main>
  );
}

function StaffApprovalCard({
  item,
  onUpdated,
}: {
  item: StaffApprovalItem;
  onUpdated: () => Promise<void>;
}) {
  const [phoneDialed, setPhoneDialed] = useState("555-0101");
  const [notes, setNotes] = useState("");
  const [busy, setBusy] = useState(false);
  const [cardError, setCardError] = useState("");

  const hasReachedCallback = item.callbacks.some(
    (cb) => cb.outcome === "reached"
  );

  async function handleLogCallback(
    outcome: "reached" | "voicemail" | "no_answer"
  ) {
    setBusy(true);
    setCardError("");
    try {
      await logStaffCallback(
        item.request_id,
        phoneDialed.trim() || "555-0101",
        outcome,
        notes.trim() || `Call-back outcome: ${outcome}`
      );
      await onUpdated();
    } catch (err) {
      setCardError(
        err instanceof Error ? err.message : "Failed to log call-back"
      );
    } finally {
      setBusy(false);
    }
  }

  async function handleDecision(decision: "approved" | "rejected") {
    setBusy(true);
    setCardError("");
    try {
      await submitStaffDecision(
        item.request_id,
        decision,
        notes.trim() || `Staff ${decision}`
      );
      await onUpdated();
    } catch (err) {
      setCardError(
        err instanceof Error ? err.message : "Failed to submit decision"
      );
    } finally {
      setBusy(false);
    }
  }

  return (
    <Card>
      <CardHeader className="pb-3">
        <div className="flex items-center justify-between">
          <div>
            <CardTitle className="text-base">
              {item.skill_id} &middot; Customer {item.customer_id}
            </CardTitle>
            <CardDescription className="text-xs">
              Request ID: {item.request_id} &middot; Specialist: {item.agent_id}
            </CardDescription>
          </div>
          <Badge variant={hasReachedCallback ? "default" : "destructive"}>
            {hasReachedCallback ? "Call-Back Verified" : "Awaiting Call-Back"}
          </Badge>
        </div>
      </CardHeader>
      <CardContent className="space-y-4 text-xs">
        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          <div className="rounded-md bg-muted/50 p-3 space-y-1">
            <p className="font-semibold text-foreground">Proposed Parameters</p>
            {Object.entries(item.values).map(([k, v]) => (
              <div key={k} className="flex justify-between gap-2">
                <span className="text-muted-foreground">{k}:</span>
                <span className="font-mono text-foreground">{String(v)}</span>
              </div>
            ))}
          </div>

          <div className="rounded-md bg-muted/50 p-3 space-y-1">
            <p className="font-semibold text-foreground">
              Policy Reasons &amp; Completed Steps
            </p>
            <ul className="list-disc list-inside text-muted-foreground">
              {item.reasons.map((r, i) => (
                <li key={i}>{r}</li>
              ))}
            </ul>
            <div className="flex flex-wrap gap-1.5 pt-2">
              {item.required_steps.map((s) => (
                <Badge
                  key={s}
                  variant={
                    item.completed_steps.includes(s) ? "default" : "outline"
                  }
                  className="text-[10px]"
                >
                  {item.completed_steps.includes(s) ? "✓ " : "○ "}
                  {s}
                </Badge>
              ))}
            </div>
          </div>
        </div>

        {/* Recorded Callbacks */}
        {item.callbacks.length > 0 && (
          <div className="space-y-1">
            <p className="font-semibold text-foreground">Recorded Call-Backs</p>
            {item.callbacks.map((cb, idx) => (
              <div
                key={idx}
                className="flex items-center justify-between rounded border px-3 py-1.5 bg-background"
              >
                <span>
                  Dialed <code className="font-mono">{cb.phone_dialed}</code>{" "}
                  by {cb.staff_id}:{" "}
                  <strong className="uppercase">{cb.outcome}</strong>
                  {cb.notes ? ` — ${cb.notes}` : ""}
                </span>
                <span className="text-muted-foreground">
                  {new Date(cb.logged_at * 1000).toLocaleTimeString()}
                </span>
              </div>
            ))}
          </div>
        )}

        {/* Call-back logger & Decision Gate */}
        <div className="rounded-md border p-3 space-y-3 bg-card">
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <div className="space-y-1">
              <Label htmlFor={`phone-${item.request_id}`} className="text-xs">
                Customer Phone on File
              </Label>
              <Input
                id={`phone-${item.request_id}`}
                value={phoneDialed}
                onChange={(e) => setPhoneDialed(e.target.value)}
                className="h-8 text-xs font-mono"
                disabled={busy}
              />
            </div>
            <div className="space-y-1">
              <Label htmlFor={`notes-${item.request_id}`} className="text-xs">
                Call-Back / Decision Notes
              </Label>
              <Input
                id={`notes-${item.request_id}`}
                value={notes}
                onChange={(e) => setNotes(e.target.value)}
                placeholder="Verified customer identity and transfer target"
                className="h-8 text-xs"
                disabled={busy}
              />
            </div>
          </div>

          <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
            <div className="flex flex-wrap gap-2">
              <Button
                type="button"
                variant="secondary"
                size="sm"
                disabled={busy}
                onClick={() => void handleLogCallback("reached")}
              >
                Log Call-Back (Reached)
              </Button>
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={busy}
                onClick={() => void handleLogCallback("voicemail")}
              >
                Log Voicemail
              </Button>
            </div>

            <div className="flex items-center gap-2">
              {!hasReachedCallback && (
                <span className="text-xs font-medium text-amber-600">
                  Log the call-back first.
                </span>
              )}
              <Button
                type="button"
                size="sm"
                disabled={busy || !hasReachedCallback}
                title={
                  !hasReachedCallback
                    ? "Log the call-back first."
                    : "Approve request"
                }
                onClick={() => void handleDecision("approved")}
              >
                Approve
              </Button>
              <Button
                type="button"
                variant="destructive"
                size="sm"
                disabled={busy}
                onClick={() => void handleDecision("rejected")}
              >
                Reject
              </Button>
            </div>
          </div>

          {cardError && <p className="text-xs text-destructive">{cardError}</p>}
        </div>
      </CardContent>
    </Card>
  );
}
