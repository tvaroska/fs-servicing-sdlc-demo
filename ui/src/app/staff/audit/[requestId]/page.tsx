"use client";

import { use, useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { useAuth } from "@/lib/auth-context";
import { fetchRequestTimeline } from "@/lib/api";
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
import type { RequestTimelineResponse } from "@/lib/types";

export default function RequestAuditTimelinePage({
  params,
}: {
  params: Promise<{ requestId: string }>;
}) {
  const { requestId } = use(params);
  const decodedId = decodeURIComponent(requestId);
  const { session } = useAuth();
  const router = useRouter();
  const [timeline, setTimeline] = useState<RequestTimelineResponse | null>(
    null
  );
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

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
    fetchRequestTimeline(decodedId)
      .then((data) => {
        if (cancelled) return;
        setTimeline(data);
        setError("");
      })
      .catch((err) => {
        if (cancelled) return;
        setError(
          err instanceof Error
            ? err.message
            : "Failed to load request audit timeline"
        );
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [session, router, decodedId]);

  if (!session || session.kind !== "staff") return null;

  return (
    <main className="flex-1 max-w-5xl mx-auto w-full p-6 space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-xl font-semibold font-mono">{decodedId}</h1>
          <p className="text-sm text-muted-foreground">
            End-to-end signed event timeline, model calls, egress guard filter
            logs, and customer notices
          </p>
        </div>
        <div className="flex items-center gap-2">
          {timeline && (
            <Badge variant="outline">Viewer Role: {timeline.viewer_role}</Badge>
          )}
          <Button
            variant="outline"
            size="sm"
            onClick={() => router.push("/staff/auditor")}
          >
            &larr; Auditor Scorecard
          </Button>
          <Button
            variant="outline"
            size="sm"
            onClick={() => router.push("/staff/queue")}
          >
            Staff Queue
          </Button>
        </div>
      </div>

      <Separator />

      {error && <p className="text-sm text-destructive">{error}</p>}
      {loading ? (
        <p className="text-sm text-muted-foreground">
          Loading request timeline...
        </p>
      ) : timeline ? (
        <div className="space-y-6">
          <Card>
            <CardHeader className="pb-2">
              <CardTitle className="text-sm font-semibold">
                Hash-Chained Audit Events ({timeline.events.length})
              </CardTitle>
              <CardDescription className="text-xs">
                Ordered by ledger sequence number with Ed25519 signature &amp;
                policy/catalog version stamps
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-3">
              {timeline.events.length === 0 ? (
                <p className="text-xs text-muted-foreground italic">
                  No events recorded for this request ID.
                </p>
              ) : (
                timeline.events.map((ev) => (
                  <div
                    key={ev.seq}
                    className="rounded-md border p-3 bg-muted/20 space-y-2 text-xs"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-2">
                        <Badge variant="secondary" className="font-mono">
                          #{ev.seq}
                        </Badge>
                        <span className="font-semibold text-foreground">
                          {ev.type}
                        </span>
                        <span className="text-muted-foreground font-mono">
                          ({ev.actor.kind}:{ev.actor.id})
                        </span>
                      </div>
                      <span className="font-mono text-[11px] text-muted-foreground">
                        {ev.at}
                      </span>
                    </div>
                    <pre className="rounded bg-background border p-2 overflow-x-auto font-mono text-[11px]">
                      {JSON.stringify(ev.data, null, 2)}
                    </pre>
                    <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] font-mono text-muted-foreground">
                      <span>
                        hash: {ev.hash.slice(0, 20)}… · prev:{" "}
                        {ev.prev_hash.slice(0, 16)}…
                      </span>
                      <span>
                        policy:{" "}
                        {String(
                          ev.versions.policy_hash || ev.versions.policy_sha || ""
                        ).slice(0, 20)}
                        …
                      </span>
                    </div>
                  </div>
                ))
              )}
            </CardContent>
          </Card>

          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <Card>
              <CardHeader className="pb-2">
                <CardTitle className="text-sm font-semibold">
                  Model Gateway Calls ({timeline.model_calls.length})
                </CardTitle>
                <CardDescription className="text-xs">
                  Prompt hashes, token counts, and role-redacted messages
                </CardDescription>
              </CardHeader>
              <CardContent className="space-y-2 text-xs">
                {timeline.model_calls.length === 0 ? (
                  <p className="text-muted-foreground italic">
                    0 model calls (deterministic path).
                  </p>
                ) : (
                  timeline.model_calls.map((mc, i) => (
                    <pre
                      key={i}
                      className="rounded border bg-muted/30 p-2 overflow-x-auto font-mono text-[11px]"
                    >
                      {JSON.stringify(mc, null, 2)}
                    </pre>
                  ))
                )}
              </CardContent>
            </Card>

            <Card>
              <CardHeader className="pb-2">
                <CardTitle className="text-sm font-semibold">
                  Egress Guard Vendor Calls ({timeline.outside_calls.length})
                </CardTitle>
                <CardDescription className="text-xs">
                  Approved scope vs fields actually transmitted outside the bank
                </CardDescription>
              </CardHeader>
              <CardContent className="space-y-2 text-xs">
                {timeline.outside_calls.length === 0 ? (
                  <p className="text-muted-foreground italic">
                    No outside vendor calls for this request.
                  </p>
                ) : (
                  timeline.outside_calls.map((oc, i) => (
                    <pre
                      key={i}
                      className="rounded border bg-muted/30 p-2 overflow-x-auto font-mono text-[11px]"
                    >
                      {JSON.stringify(oc, null, 2)}
                    </pre>
                  ))
                )}
              </CardContent>
            </Card>
          </div>

          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <Card>
              <CardHeader className="pb-2">
                <CardTitle className="text-sm font-semibold">
                  Agent A2A Hops ({timeline.agent_outbound.length} outbound /{" "}
                  {timeline.agent_inbound.length} inbound)
                </CardTitle>
              </CardHeader>
              <CardContent className="space-y-2 text-xs">
                {timeline.agent_outbound.length === 0 ? (
                  <p className="text-muted-foreground italic">
                    No specialist A2A hops recorded.
                  </p>
                ) : (
                  timeline.agent_outbound.map((hop, i) => (
                    <div
                      key={i}
                      className="rounded border bg-muted/30 px-3 py-2 font-mono text-[11px]"
                    >
                      {String(hop.mode || "")} &rarr; {String(hop.agent || "")} /{" "}
                      {String(hop.skill || "")} [{String(hop.status || "")}]
                    </div>
                  ))
                )}
              </CardContent>
            </Card>

            <Card>
              <CardHeader className="pb-2">
                <CardTitle className="text-sm font-semibold">
                  Customer Notices ({timeline.notices.length})
                </CardTitle>
              </CardHeader>
              <CardContent className="space-y-2 text-xs">
                {timeline.notices.length === 0 ? (
                  <p className="text-muted-foreground italic">
                    No customer notices sent.
                  </p>
                ) : (
                  timeline.notices.map((n) => (
                    <div
                      key={n.notice_id}
                      className="rounded border bg-muted/30 p-2.5 space-y-1"
                    >
                      <div className="flex justify-between font-mono text-[11px] text-muted-foreground">
                        <span>
                          [{n.channel.toUpperCase()}] {n.destination}
                        </span>
                        <span>{n.at}</span>
                      </div>
                      <p className="font-medium">{n.subject}</p>
                      <p className="text-muted-foreground">{n.body}</p>
                    </div>
                  ))
                )}
              </CardContent>
            </Card>
          </div>
        </div>
      ) : null}
    </main>
  );
}
