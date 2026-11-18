"use client";

import { useCallback, useEffect, useState } from "react";
import Link from "next/link";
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
import {
  isStepCompleted,
  type StaffApprovalItem,
  type StaffQueueResponse,
} from "@/lib/types";

export default function StaffQueuePage() {
  const { session } = useAuth();
  const router = useRouter();
  const [queue, setQueue] = useState<StaffQueueResponse>({
    approvals: [],
    handoffs: [],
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
    let cancelled = false;
    fetchStaffQueue()
      .then((data) => {
        if (cancelled) return;
        setQueue(data);
        setError("");
      })
      .catch((err) => {
        if (cancelled) return;
        setError(
          err instanceof Error ? err.message : "Failed to load staff queue"
        );
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    const timer = setInterval(() => void loadQueue(), 3000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [session, router, loadQueue]);

  if (!session || session.kind !== "staff") return null;

  const pendingApprovals = queue.approvals.filter(
    (a) => a.status === "pending"
  );
  const resolvedApprovals = queue.approvals.filter(
    (a) => a.status !== "pending"
  );
  const fraudCases = queue.handoffs.filter(
    (h) => h.tag === "fraud_case" || h.tag === "possible_takeover"
  );
  const customerHandoffs = queue.handoffs.filter(
    (h) => h.tag !== "fraud_case" && h.tag !== "possible_takeover"
  );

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
            onClick={() => router.push("/staff/auditor")}
          >
            Auditor Check
          </Button>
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
              <Badge variant="secondary">{pendingApprovals.length}</Badge>
            </div>
            {pendingApprovals.length === 0 ? (
              <Card>
                <CardContent className="p-6 text-sm text-muted-foreground">
                  No pending staff approval requests right now.
                </CardContent>
              </Card>
            ) : (
              pendingApprovals.map((item) => (
                <StaffApprovalCard
                  key={item.approval_id}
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
                  <Badge variant="outline">{customerHandoffs.length}</Badge>
                </div>
                <CardDescription className="text-xs">
                  Escalated conversations &amp; specialist assistance
                </CardDescription>
              </CardHeader>
              <CardContent className="space-y-2 text-xs">
                {customerHandoffs.length === 0 ? (
                  <p className="text-muted-foreground italic">
                    No active handoffs.
                  </p>
                ) : (
                  customerHandoffs.map((h) => (
                    <div
                      key={h.handoff_id}
                      className="rounded border p-2.5 bg-muted/40 space-y-1"
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span className="font-medium">
                          {h.customer_name
                            ? `${h.customer_name} (${h.customer_id})`
                            : `Customer ${h.customer_id}`}
                          {h.customer_phone ? ` · ${h.customer_phone}` : ""} &middot;{" "}
                          <Badge variant="outline" className="text-[10px]">
                            {h.tag}
                          </Badge>
                        </span>
                        <Link
                          href={`/staff/audit/${encodeURIComponent(h.request_id)}`}
                          className="font-mono text-primary hover:underline"
                        >
                          {h.request_id}
                        </Link>
                      </div>
                      <p className="text-muted-foreground">{h.summary}</p>
                    </div>
                  ))
                )}
              </CardContent>
            </Card>

            <Card>
              <CardHeader className="pb-2">
                <div className="flex items-center justify-between">
                  <CardTitle className="text-sm font-semibold">
                    Fraud &amp; Security Cases
                  </CardTitle>
                  <Badge
                    variant={fraudCases.length > 0 ? "destructive" : "outline"}
                  >
                    {fraudCases.length}
                  </Badge>
                </div>
                <CardDescription className="text-xs">
                  Policy stops, fraud triggers, and OTP takeover lockouts
                </CardDescription>
              </CardHeader>
              <CardContent className="space-y-2 text-xs">
                {fraudCases.length === 0 ? (
                  <p className="text-muted-foreground italic">
                    No open fraud or security cases.
                  </p>
                ) : (
                  fraudCases.map((f) => (
                    <div
                      key={f.handoff_id}
                      className="rounded border border-destructive/30 p-2.5 bg-destructive/5 space-y-1"
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span className="font-medium">
                          {f.customer_name
                            ? `${f.customer_name} (${f.customer_id})`
                            : `Customer ${f.customer_id}`}
                          {f.customer_phone ? ` · ${f.customer_phone}` : ""} &middot;{" "}
                          <Badge variant="destructive" className="text-[10px]">
                            {f.tag}
                          </Badge>
                        </span>
                        <Link
                          href={`/staff/audit/${encodeURIComponent(f.request_id)}`}
                          className="font-mono text-primary hover:underline"
                        >
                          {f.request_id}
                        </Link>
                      </div>
                      <p className="text-muted-foreground">{f.summary}</p>
                    </div>
                  ))
                )}
              </CardContent>
            </Card>
          </div>

          {resolvedApprovals.length > 0 && (
            <section className="space-y-2">
              <h2 className="text-sm font-semibold text-muted-foreground">
                Recently Resolved Staff Approvals ({resolvedApprovals.length})
              </h2>
              <div className="grid gap-2">
                {resolvedApprovals.map((item) => (
                  <div
                    key={item.approval_id}
                    className="rounded border bg-card px-4 py-2.5 text-xs flex items-center justify-between"
                  >
                    <div>
                      <span className="font-medium">{item.action}</span> &middot;
                      Customer {item.customer_id} &middot;{" "}
                      <span className="font-mono text-muted-foreground">
                        {item.approval_id}
                      </span>
                    </div>
                    <div className="flex items-center gap-3">
                      <Badge
                        variant={
                          item.status === "approved" ? "default" : "secondary"
                        }
                      >
                        {item.status}
                      </Badge>
                      <Link
                        href={`/staff/audit/${encodeURIComponent(item.request_id)}`}
                        className="font-mono text-primary hover:underline"
                      >
                        Audit Trail &rarr;
                      </Link>
                    </div>
                  </div>
                ))}
              </div>
            </section>
          )}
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
  const [notes, setNotes] = useState("");
  const [busy, setBusy] = useState(false);
  const [cardError, setCardError] = useState("");

  const hasReachedCallback = item.callbacks.some(
    (cb) => cb.outcome === "reached"
  );

  async function handleLogCallback(
    outcome: "reached" | "voicemail" | "no_answer"
  ) {
    if (!notes.trim()) {
      setCardError(
        "Please enter call-back verification notes before logging the outbound call."
      );
      return;
    }
    setBusy(true);
    setCardError("");
    try {
      await logStaffCallback(item.approval_id, outcome, notes.trim());
      await onUpdated();
    } catch (err) {
      setCardError(
        err instanceof Error ? err.message : "Failed to log call-back"
      );
    } finally {
      setBusy(false);
    }
  }

  async function handleDecision(decision: "approve" | "reject") {
    setBusy(true);
    setCardError("");
    try {
      await submitStaffDecision(
        item.approval_id,
        decision,
        notes.trim() || `Staff ${decision}`
      );
      await onUpdated();
    } catch (err) {
      const msg =
        err instanceof Error ? err.message : "Failed to submit decision";
      setCardError(
        !hasReachedCallback && decision === "approve"
          ? "Log a reached customer call-back before approving (Log the call-back first.)"
          : msg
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
              {item.action} &middot;{" "}
              {item.customer_name
                ? `${item.customer_name} (${item.customer_id})`
                : `Customer ${item.customer_id}`}
              {item.customer_phone
                ? ` · Phone on file: ${item.customer_phone}`
                : ""}
            </CardTitle>
            <CardDescription className="text-xs">
              Approval{" "}
              <span className="font-mono">{item.approval_id}</span> &middot;
              Specialist: {item.specialist} &middot;{" "}
              <Link
                href={`/staff/audit/${encodeURIComponent(item.request_id)}`}
                className="font-mono text-primary hover:underline"
              >
                {item.request_id}
              </Link>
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
              {item.required_steps.map((s) => {
                const done = isStepCompleted(item.completed_steps, s);
                return (
                  <Badge
                    key={s}
                    variant={done ? "default" : "outline"}
                    className="text-[10px]"
                  >
                    {done ? "✓ " : "○ "}
                    {s}
                  </Badge>
                );
              })}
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
                  Logged by <code className="font-mono">{cb.staff_id}</code>:{" "}
                  <strong className="uppercase">{cb.outcome}</strong>
                  {cb.notes ? ` — ${cb.notes}` : ""}
                </span>
                <span className="text-muted-foreground font-mono">
                  {cb.logged_at}
                </span>
              </div>
            ))}
          </div>
        )}

        {/* Call-back logger & Decision Gate */}
        <div className="rounded-md border p-3 space-y-3 bg-card">
          <div className="space-y-1">
            <Label htmlFor={`notes-${item.approval_id}`} className="text-xs">
              Call-Back / Decision Notes (Outbound to Customer Phone on File)
            </Label>
            <Input
              id={`notes-${item.approval_id}`}
              value={notes}
              onChange={(e) => setNotes(e.target.value)}
              placeholder="Confirmed customer identity and payout account on file"
              className="h-8 text-xs"
              disabled={busy}
            />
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
                disabled={busy}
                title={
                  !hasReachedCallback
                    ? "Log the call-back first."
                    : "Approve request"
                }
                onClick={() => void handleDecision("approve")}
              >
                Approve
              </Button>
              <Button
                type="button"
                variant="destructive"
                size="sm"
                disabled={busy}
                onClick={() => void handleDecision("reject")}
              >
                Reject
              </Button>
            </div>
          </div>

          {cardError && (
            <div
              role="alert"
              className="rounded border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs font-medium text-destructive"
            >
              {cardError}
            </div>
          )}
        </div>
      </CardContent>
    </Card>
  );
}
