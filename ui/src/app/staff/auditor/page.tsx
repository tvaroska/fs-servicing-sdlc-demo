"use client";

import { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useAuth } from "@/lib/auth-context";
import { fetchAuditorCheck } from "@/lib/api";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Separator } from "@/components/ui/separator";
import type { AuditorCheckReport } from "@/lib/types";

export default function StaffAuditorPage() {
  const { session } = useAuth();
  const router = useRouter();
  const [report, setReport] = useState<AuditorCheckReport | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  const loadReport = useCallback(async () => {
    setLoading(true);
    try {
      const data = await fetchAuditorCheck();
      setReport(data);
      setError("");
    } catch (err) {
      setError(
        err instanceof Error
          ? err.message
          : "Failed to run auditor compliance check"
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
    fetchAuditorCheck()
      .then((data) => {
        if (cancelled) return;
        setReport(data);
        setError("");
      })
      .catch((err) => {
        if (cancelled) return;
        setError(
          err instanceof Error
            ? err.message
            : "Failed to run auditor compliance check"
        );
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [session, router]);

  if (!session || session.kind !== "staff") return null;

  return (
    <main className="flex-1 max-w-6xl mx-auto w-full px-6 py-4 space-y-3">
      <div className="flex items-center justify-between gap-4">
        <div>
          <h1 className="text-lg font-semibold">
            Independent Auditor Scorecard
          </h1>
          <p className="text-xs text-muted-foreground">
            Ed25519 hash-chained audit ledger, daily anchor verification,
            cross-log reconciliation, data minimization, and approval gate proof
          </p>
        </div>
        <div className="flex items-center gap-2 shrink-0">
          <Button
            variant="outline"
            size="sm"
            onClick={() => router.push("/staff/queue")}
          >
            Staff Queue
          </Button>
          <Button variant="outline" size="sm" onClick={() => void loadReport()}>
            Re-Verify Ledger
          </Button>
        </div>
      </div>

      <Separator />

      {error && (
        <Card className="border-destructive/40 bg-destructive/5">
          <CardContent className="p-4 text-sm text-destructive">
            {error} (Sign in as <code className="font-mono">auditor</code>,{" "}
            <code className="font-mono">dana</code>, or{" "}
            <code className="font-mono">coo</code> to run full audit
            verification.)
          </CardContent>
        </Card>
      )}

      {loading && !report ? (
        <p className="text-sm text-muted-foreground">
          Verifying hash chain, daily anchors, and cross-service logs...
        </p>
      ) : report ? (
        <div className="space-y-3">
          {/* Top Verdict Banner */}
          <div
            className={`rounded-lg border px-4 py-2.5 flex flex-wrap items-center justify-between gap-4 ${
              report.passed
                ? "border-emerald-600/30 bg-emerald-500/10"
                : "border-destructive/40 bg-destructive/10"
            }`}
          >
            <div className="space-y-0.5">
              <div className="flex items-center gap-2">
                <Badge variant={report.passed ? "default" : "destructive"}>
                  {report.passed ? "AUDIT PASS" : "AUDIT FAIL"}
                </Badge>
                <span className="font-semibold text-sm">
                  {report.passed
                    ? "All hash chains, anchors, approval gates, and data-scope checks agree."
                    : "Audit verification detected a tamper, missing approval, or log discrepancy."}
                </span>
              </div>
              {report.chain_error && (
                <p className="text-xs text-destructive font-mono">
                  Chain error: {report.chain_error}
                </p>
              )}
              {report.anchor_error && (
                <p className="text-xs text-destructive font-mono">
                  Anchor error: {report.anchor_error}
                </p>
              )}
            </div>
            <div className="text-right">
              <div className="text-xl font-bold font-mono">
                {(report.compliance_rate * 100).toFixed(1)}%
              </div>
              <div className="text-[11px] text-muted-foreground">
                Compliance across {report.total_events} events &middot;{" "}
                {report.total_requests} requests
              </div>
            </div>
          </div>

          {/* 6 Governance Invariant Cards */}
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-2.5">
            <MetricCard
              title="Hash Chain & Signatures"
              value={report.chain_valid ? "Verified" : "Tampered"}
              ok={report.chain_valid}
              caption={`${report.total_events} signed events · ${report.anchors_checked} daily ${
                report.anchors_checked === 1 ? "anchor" : "anchors"
              } (${report.anchors_valid ? "valid" : "mismatch"})`}
            />
            <MetricCard
              title="Cross-Log Reconciliation"
              value={report.logs_agree ? "Logs Agree" : "Mismatch"}
              ok={report.logs_agree}
              caption={
                report.log_discrepancies.length === 0
                  ? "Records, Model Gateway, Egress Guard, Core & Vendor match"
                  : report.log_discrepancies.join("; ")
              }
            />
            <MetricCard
              title="Actions Missing Approval"
              value={String(report.missing_approvals_count)}
              ok={report.missing_approvals_count === 0}
              caption="State-changing core receipts without valid policy token"
            />
            <MetricCard
              title="Fields Over-Shared Outside"
              value={String(report.overshared_fields_count)}
              ok={report.overshared_fields_count === 0}
              caption={`Across ${report.outside_calls_total} vendor calls through Egress Guard`}
            />
            <MetricCard
              title="Policy & Card Stamping"
              value={
                report.versions_stamped
                  ? "100% Stamped"
                  : `${report.unstamped_events_count} Unstamped`
              }
              ok={report.versions_stamped}
              caption={`Every event stamped · ${report.baseline_approvals_count ?? 6} baseline + ${report.four_eyes_approvals_count ?? 0} four-eyes catalog approvals`}
            />
            <MetricCard
              title="Security Stops Recorded"
              value={`${report.blocked_bypasses} Blocked · ${report.otp_lockouts} ${
                report.otp_lockouts === 1 ? "Lockout" : "Lockouts"
              }`}
              ok={true}
              caption={`${report.handoffs_opened} human handoffs / fraud cases opened`}
            />
          </div>

          {/* Request Audit Table */}
          <Card className="py-3 gap-2">
            <CardHeader className="pb-1 px-4">
              <div className="flex items-center justify-between">
                <CardTitle className="text-sm font-semibold">
                  Audited Request Ledger ({report.recent_requests.length})
                </CardTitle>
                <span className="text-[11px] text-muted-foreground font-mono">
                  Model calls: {report.model_calls_per_request.total} total &middot;{" "}
                  {report.model_calls_per_request.zero_call_requests} zero-call form &middot;{" "}
                  mean {report.model_calls_per_request.mean}/req
                </span>
              </div>
              <CardDescription className="text-xs">
                Click any request ID to inspect its signed event chain, model
                calls, vendor egress fields, and notices
              </CardDescription>
            </CardHeader>
            <CardContent className="px-4">
              {report.recent_requests.length === 0 ? (
                <p className="text-xs text-muted-foreground italic py-2">
                  No requests recorded yet.
                </p>
              ) : (
                <div className="overflow-x-auto">
                  <table className="w-full text-xs border-collapse">
                    <thead>
                      <tr className="border-b text-left text-muted-foreground">
                        <th className="py-1.5 pr-3 font-medium">Request ID</th>
                        <th className="py-1.5 pr-3 font-medium">Scenario / Action</th>
                        <th className="py-1.5 pr-3 font-medium">Outcome</th>
                        <th className="py-1.5 pr-3 font-medium">Events</th>
                        <th className="py-1.5 pr-3 font-medium">Model Calls</th>
                        <th className="py-1.5 pr-3 font-medium">Vendor Calls</th>
                        <th className="py-1.5 pr-3 font-medium">Receipts</th>
                        <th className="py-1.5 font-medium">Blocks / Lockout</th>
                      </tr>
                    </thead>
                    <tbody>
                      {report.recent_requests.map((r) => (
                        <tr
                          key={r.request_id}
                          className="border-b last:border-0 hover:bg-muted/30"
                        >
                          <td className="py-1.5 pr-3 font-mono">
                            <Link
                              href={`/staff/audit/${encodeURIComponent(r.request_id)}`}
                              className="text-primary hover:underline"
                            >
                              {r.request_id}
                            </Link>
                          </td>
                          <td className="py-1.5 pr-3 text-foreground">
                            {r.scenario || "Customer servicing request"}
                          </td>
                          <td className="py-1.5 pr-3">
                            <Badge
                              variant={
                                r.outcome === "completed"
                                  ? "default"
                                  : r.outcome === "blocked" ||
                                      r.outcome === "otp_locked"
                                    ? "destructive"
                                    : "secondary"
                              }
                              className="text-[10px]"
                            >
                              {r.outcome}
                            </Badge>
                          </td>
                          <td className="py-1.5 pr-3 font-mono">
                            {r.event_count}
                          </td>
                          <td className="py-1.5 pr-3 font-mono">
                            {r.model_calls}
                          </td>
                          <td className="py-1.5 pr-3 font-mono">
                            {r.outside_calls}
                          </td>
                          <td className="py-1.5 pr-3 font-mono">
                            {r.receipts.length > 0
                              ? r.receipts.join(", ")
                              : "—"}
                          </td>
                          <td className="py-1.5 font-mono">
                            {r.blocked_attempts}
                            {r.otp_locked ? " · LOCKED" : ""}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </CardContent>
          </Card>

          {/* Model Call Economics */}
          <Card className="py-3 gap-2">
            <CardHeader className="pb-1 px-4">
              <CardTitle className="text-sm font-semibold">
                Model Call Footprint per Servicing Request
              </CardTitle>
              <CardDescription className="text-xs">
                Structured service forms run deterministically with 0 model
                calls; chat turns route through the Model Gateway
              </CardDescription>
            </CardHeader>
            <CardContent className="grid grid-cols-2 sm:grid-cols-5 gap-4 text-xs pt-1 px-4">
              <div>
                <p className="text-muted-foreground">Total Model Calls</p>
                <p className="text-base font-semibold font-mono">
                  {report.model_calls_per_request.total}
                </p>
              </div>
              <div>
                <p className="text-muted-foreground">Servicing Requests</p>
                <p className="text-base font-semibold font-mono">
                  {report.model_calls_per_request.servicing_requests}
                </p>
              </div>
              <div>
                <p className="text-muted-foreground">0-Call Form Requests</p>
                <p className="text-base font-semibold font-mono">
                  {report.model_calls_per_request.zero_call_requests}
                </p>
              </div>
              <div>
                <p className="text-muted-foreground">Mean Calls / Request</p>
                <p className="text-base font-semibold font-mono">
                  {report.model_calls_per_request.mean}
                </p>
              </div>
              <div>
                <p className="text-muted-foreground">Min / Max Calls</p>
                <p className="text-base font-semibold font-mono">
                  {report.model_calls_per_request.min} /{" "}
                  {report.model_calls_per_request.max}
                </p>
              </div>
            </CardContent>
          </Card>
        </div>
      ) : null}
    </main>
  );
}

function MetricCard({
  title,
  value,
  ok,
  caption,
}: {
  title: string;
  value: string;
  ok: boolean;
  caption: string;
}) {
  return (
    <Card className="py-2.5 gap-1">
      <CardHeader className="pb-0 px-3.5">
        <div className="flex items-center justify-between">
          <CardDescription className="text-xs font-medium text-muted-foreground">
            {title}
          </CardDescription>
          <Badge variant={ok ? "default" : "destructive"} className="text-[10px]">
            {ok ? "OK" : "FAIL"}
          </Badge>
        </div>
        <CardTitle className="text-base font-mono">{value}</CardTitle>
      </CardHeader>
      <CardContent className="px-3.5">
        <p className="text-[11px] text-muted-foreground">{caption}</p>
      </CardContent>
    </Card>
  );
}
