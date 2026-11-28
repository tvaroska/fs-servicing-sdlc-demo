"use client";

import { useCallback, useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { useAuth } from "@/lib/auth-context";
import {
  fetchCatalogEntries,
  reviewCatalogAgent,
  secondApproveCatalogAgent,
  suspendCatalogAgent,
  uploadVendorCard,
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
import type { CatalogEntryItem } from "@/lib/types";

const SERVICING_EXTENSION_URI =
  "https://github.com/tvaroska/fs-servicing/ext/servicing/v1";

interface ExtractedSkillSpec {
  data_scope?: string[];
  modes?: string[];
}

function extractRequestedSkills(
  card: Record<string, unknown>
): Record<string, ExtractedSkillSpec> {
  const caps = (card.capabilities ?? {}) as {
    extensions?: Array<{ uri?: string; params?: { skills?: Record<string, ExtractedSkillSpec> } }>;
  };
  const exts = caps.extensions ?? [];
  for (const ext of exts) {
    if (ext.uri === SERVICING_EXTENSION_URI && ext.params?.skills) {
      return ext.params.skills;
    }
  }
  return {};
}

export default function StaffCatalogPage() {
  const { session } = useAuth();
  const router = useRouter();
  const [entries, setEntries] = useState<CatalogEntryItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [vendorJson, setVendorJson] = useState("");
  const [uploading, setUploading] = useState(false);

  const loadCatalog = useCallback(async () => {
    try {
      const data = await fetchCatalogEntries();
      setEntries(data);
      setError("");
    } catch (err) {
      setError(
        err instanceof Error ? err.message : "Failed to load catalog entries"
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
    fetchCatalogEntries()
      .then((data) => {
        if (cancelled) return;
        setEntries(data);
        setError("");
      })
      .catch((err) => {
        if (cancelled) return;
        setError(
          err instanceof Error ? err.message : "Failed to load catalog entries"
        );
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    const timer = setInterval(loadCatalog, 4000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [session, router, loadCatalog]);

  if (!session || session.kind !== "staff") return null;

  const statusOrder: Record<string, number> = {
    pending: 0,
    reviewed: 1,
    suspended: 2,
    approved: 3,
  };
  const sortedEntries = entries.slice().sort((a, b) => {
    const sa = statusOrder[a.status] ?? 4;
    const sb = statusOrder[b.status] ?? 4;
    if (sa !== sb) return sa - sb;
    return a.name.localeCompare(b.name);
  });

  async function handleUploadVendorCard() {
    if (!vendorJson.trim()) return;
    setUploading(true);
    setError("");
    try {
      const parsed = JSON.parse(vendorJson) as Record<string, unknown>;
      await uploadVendorCard(parsed);
      setVendorJson("");
      await loadCatalog();
    } catch (err) {
      setError(
        err instanceof Error ? err.message : "Invalid signed vendor card JSON"
      );
    } finally {
      setUploading(false);
    }
  }

  return (
    <main className="flex-1 max-w-5xl mx-auto w-full p-6 space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-xl font-semibold">
            Agent Catalog Governance (Review, Second Approval &amp; Kill Switch)
          </h1>
          <p className="text-sm text-muted-foreground">
            Per-skill personal-data scopes, broad-scope warnings, two-person
            sign-off (Dana + COO), and emergency suspension
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Button
            variant="outline"
            size="sm"
            onClick={() => router.push("/staff/queue")}
          >
            Priya&apos;s Queue
          </Button>
          <Button variant="outline" size="sm" onClick={() => void loadCatalog()}>
            Refresh Catalog
          </Button>
        </div>
      </div>

      <Separator />

      {error && <p className="text-sm text-destructive">{error}</p>}

      <Card>
        <CardHeader className="pb-3">
          <CardTitle className="text-sm">
            Upload Signed Vendor AgentCard (Ed25519 JWS)
          </CardTitle>
          <CardDescription className="text-xs">
            Verified against config/vendors.yaml public key; new or updated
            cards enter Pending review status.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3">
          <Input
            placeholder='Paste signed AgentCard JSON ({"name":"card_services","version":"2.0.0",...})'
            value={vendorJson}
            onChange={(e) => setVendorJson(e.target.value)}
          />
          <Button
            size="sm"
            disabled={uploading || !vendorJson.trim()}
            onClick={() => void handleUploadVendorCard()}
          >
            {uploading ? "Verifying Signature..." : "Verify & Upload Vendor Card"}
          </Button>
        </CardContent>
      </Card>

      {loading ? (
        <p className="text-sm text-muted-foreground">Loading catalog...</p>
      ) : (
        <div className="space-y-4">
          {sortedEntries.map((entry) => (
            <CatalogEntryCard
              key={`${entry.name}:${entry.card_sha}:${entry.status}`}
              entry={entry}
              staffRole={session.role}
              onUpdated={loadCatalog}
            />
          ))}
        </div>
      )}
    </main>
  );
}

function CatalogEntryCard({
  entry,
  staffRole,
  onUpdated,
}: {
  entry: CatalogEntryItem;
  staffRole: string;
  onUpdated: () => Promise<void>;
}) {
  const requestedSkills = extractRequestedSkills(entry.card);
  const skillNames = Object.keys(requestedSkills);

  const [scopeTextBySkill, setScopeTextBySkill] = useState<Record<string, string>>(
    () => {
      const init: Record<string, string> = {};
      for (const skill of skillNames) {
        const current =
          entry.approved_scopes?.[skill] ??
          requestedSkills[skill]?.data_scope ??
          [];
        init[skill] = current.join(", ");
      }
      return init;
    }
  );
  const [grantAllSkillsPersonalData, setGrantAllSkillsPersonalData] =
    useState(false);
  const [sendBackReason, setSendBackReason] = useState("");
  const [suspendReason, setSuspendReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [localError, setLocalError] = useState("");

  const canReview = staffRole === "risk";
  const canSecondApprove = staffRole === "coo";
  const canSuspend = staffRole === "risk" || staffRole === "coo";

  async function handleReviewSubmit() {
    setBusy(true);
    setLocalError("");
    try {
      const scopesPayload: Record<string, string[]> = {};
      if (grantAllSkillsPersonalData) {
        scopesPayload["*"] = ["card_token", "mailing_address"];
      } else {
        for (const skill of skillNames) {
          const raw = scopeTextBySkill[skill] ?? "";
          scopesPayload[skill] = raw
            .split(",")
            .map((s) => s.trim())
            .filter(Boolean);
        }
      }
      await reviewCatalogAgent(entry.name, "approve", scopesPayload, entry.card_sha);
      await onUpdated();
    } catch (err) {
      setLocalError(err instanceof Error ? err.message : "Review failed");
    } finally {
      setBusy(false);
    }
  }

  async function handleCooDecision(decision: "approve" | "send_back") {
    setBusy(true);
    setLocalError("");
    try {
      await secondApproveCatalogAgent(
        entry.name,
        decision,
        sendBackReason,
        entry.card_sha
      );
      setSendBackReason("");
      await onUpdated();
    } catch (err) {
      setLocalError(
        err instanceof Error ? err.message : "Second approval failed"
      );
    } finally {
      setBusy(false);
    }
  }

  async function handleSuspend() {
    setBusy(true);
    setLocalError("");
    try {
      await suspendCatalogAgent(entry.name, suspendReason);
      await onUpdated();
    } catch (err) {
      setLocalError(err instanceof Error ? err.message : "Suspension failed");
    } finally {
      setBusy(false);
    }
  }

  return (
    <Card>
      <CardHeader className="pb-3">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-2">
            <CardTitle className="text-base">{entry.name}</CardTitle>
            <Badge variant="outline">{entry.kind}</Badge>
            <Badge
              variant={
                entry.status === "approved"
                  ? "default"
                  : entry.status === "suspended"
                  ? "destructive"
                  : "secondary"
              }
            >
              {entry.status}
            </Badge>
            {entry.broad_personal_data && (
              <Badge variant="destructive">
                broad_personal_data: personal data granted across skills
              </Badge>
            )}
          </div>
          <span className="text-xs font-mono text-muted-foreground">
            v{String(entry.card.version ?? "1.0.0")} • {entry.image_digest}
          </span>
        </div>
        <CardDescription className="text-xs">
          Card SHA-256: <span className="font-mono">{entry.card_sha.slice(0, 16)}…</span>
          {entry.reviewed_by && ` • Reviewed by: ${entry.reviewed_by}`}
          {entry.second_approved_by &&
            ` • Second Approved by: ${entry.second_approved_by}`}
        </CardDescription>
      </CardHeader>

      <CardContent className="space-y-4">
        {entry.send_back_reason && (
          <div className="rounded border border-amber-500/40 bg-amber-500/10 p-2.5 text-xs">
            <span className="font-semibold">Sent Back by COO: </span>
            {entry.send_back_reason}
          </div>
        )}

        <div className="space-y-2">
          <p className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
            Declared Skills &amp; Data Scope Diff
          </p>
          <div className="grid gap-2">
            {skillNames.map((skill) => {
              const reqScopes = requestedSkills[skill]?.data_scope ?? [];
              const appScopes = entry.approved_scopes?.[skill] ?? [];
              return (
                <div
                  key={skill}
                  className="rounded border bg-muted/20 p-2.5 text-xs flex flex-col gap-1.5"
                >
                  <div className="flex items-center justify-between">
                    <span className="font-mono font-semibold">{skill}</span>
                    <span className="text-muted-foreground">
                      Card requested:{" "}
                      <code className="font-mono">
                        {reqScopes.length ? reqScopes.join(", ") : "none"}
                      </code>{" "}
                      | Approved:{" "}
                      <code className="font-mono">
                        {appScopes.length ? appScopes.join(", ") : "none"}
                      </code>
                    </span>
                  </div>
                  {canReview && entry.status === "pending" && (
                    <div className="flex items-center gap-2 pt-1">
                      <Label className="text-xs w-36">
                        Approved scope ({skill}):
                      </Label>
                      <Input
                        className="h-7 text-xs font-mono"
                        value={scopeTextBySkill[skill] ?? ""}
                        disabled={grantAllSkillsPersonalData}
                        onChange={(e) =>
                          setScopeTextBySkill((prev) => ({
                            ...prev,
                            [skill]: e.target.value,
                          }))
                        }
                      />
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        </div>

        {canReview && entry.status === "pending" && (
          <div className="rounded border p-3 space-y-3 bg-background">
            <div className="flex items-center justify-between">
              <Label className="text-xs font-medium">
                First Reviewer (Dana — Risk): Scope Assignment
              </Label>
              <label className="flex items-center gap-1.5 text-xs text-muted-foreground cursor-pointer">
                <input
                  type="checkbox"
                  checked={grantAllSkillsPersonalData}
                  onChange={(e) =>
                    setGrantAllSkillsPersonalData(e.target.checked)
                  }
                />
                Grant personal data to all skills (*)
              </label>
            </div>
            <Button
              size="sm"
              disabled={busy}
              onClick={() => void handleReviewSubmit()}
            >
              Submit Risk Review for COO Second Approval
            </Button>
          </div>
        )}

        {canSecondApprove && entry.status === "reviewed" && (
          <div className="rounded border p-3 space-y-3 bg-background">
            <p className="text-xs font-semibold">
              Second Approver (COO): Sign-Off or Send Back
            </p>
            {entry.broad_personal_data && (
              <p className="text-xs text-destructive font-medium">
                Flagged: broad_personal_data is true. Personal data (e.g.
                mailing_address) is granted to multiple or all skills.
              </p>
            )}
            <div className="flex items-center gap-2">
              <Input
                className="h-8 text-xs"
                placeholder="Reason (required to send back to Dana)"
                value={sendBackReason}
                onChange={(e) => setSendBackReason(e.target.value)}
              />
              <Button
                size="sm"
                variant="outline"
                disabled={busy || !sendBackReason.trim()}
                onClick={() => void handleCooDecision("send_back")}
              >
                Send Back
              </Button>
              <Button
                size="sm"
                disabled={busy}
                onClick={() => void handleCooDecision("approve")}
              >
                Second Approve (Go Live)
              </Button>
            </div>
          </div>
        )}

        {canSuspend && entry.status !== "suspended" && (
          <div className="flex items-center justify-between gap-2 pt-2 border-t">
            <Input
              className="h-8 text-xs max-w-md"
              placeholder="Enter reason for emergency suspension (required)"
              value={suspendReason}
              onChange={(e) => setSuspendReason(e.target.value)}
            />
            <Button
              size="sm"
              variant="destructive"
              disabled={busy || !suspendReason.trim()}
              onClick={() => void handleSuspend()}
            >
              Suspend Agent &amp; Revoke Keys
            </Button>
          </div>
        )}

        {localError && <p className="text-xs text-destructive">{localError}</p>}
      </CardContent>
    </Card>
  );
}
