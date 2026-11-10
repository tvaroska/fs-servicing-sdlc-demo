"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import {
  createConversation,
  fetchAgents,
  fetchConversationUpdates,
} from "@/lib/api";
import { SchemaForm } from "@/components/schema-form";
import { ApprovalCardView } from "@/components/chat-panel";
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
import {
  isStepCompleted,
  type AgentCard,
  type ConversationTurnResponse,
  type InputSchema,
  type ServicingSkillExtension,
} from "@/lib/types";

const SERVICING_EXTENSION_URI =
  "https://github.com/tvaroska/fs-servicing/ext/servicing/v1";

const SERVICE_VERIFICATION_BADGES: Record<
  string,
  { label: string; variant: "secondary" | "outline" | "default" }
> = {
  freeze_card: { label: "Instant · No code needed", variant: "secondary" },
  mail_hold: { label: "Instant · No code needed", variant: "secondary" },
  open_account: { label: "Review & consent", variant: "secondary" },
  address_change: { label: "Verification code", variant: "outline" },
  replace_card: { label: "Verification code", variant: "outline" },
  close_account: {
    label: "Verification & banker review",
    variant: "outline",
  },
};

function getServiceVerificationBadge(svc: ServiceOption): {
  label: string;
  variant: "secondary" | "outline" | "default";
} {
  return (
    SERVICE_VERIFICATION_BADGES[svc.skillId] || {
      label: "Verification required",
      variant: "outline",
    }
  );
}

export interface ServiceOption {
  skillId: string;
  agentName: string;
  displayName: string;
  description: string;
  riskTier: string;
  disclosure?: string;
  inputSchema?: InputSchema;
}

function findCardServicingParams(card: AgentCard): {
  display_name?: string;
  risk_tier?: string;
  skills?: Record<string, ServicingSkillExtension>;
} {
  const entries = card.capabilities?.extensions ?? [];
  for (const entry of entries) {
    if (entry.uri === SERVICING_EXTENSION_URI && entry.params) {
      return entry.params;
    }
  }
  return {};
}

function extractServiceOptions(cards: AgentCard[]): ServiceOption[] {
  const options: ServiceOption[] = [];
  for (const card of cards) {
    const capParams = findCardServicingParams(card);
    if (card.skills && card.skills.length > 0) {
      for (const skill of card.skills) {
        const ext =
          capParams.skills?.[skill.id] ||
          skill.extensions?.["ext/servicing/v1"];
        if (
          ext?.modes &&
          ext.modes.includes("chat") &&
          !ext.modes.includes("form")
        ) {
          continue;
        }
        options.push({
          skillId: skill.id,
          agentName: card.name,
          displayName:
            ext?.display_name ||
            skill.name ||
            capParams.display_name ||
            card.name,
          description: skill.description || card.description,
          riskTier:
            ext?.risk_tier ||
            capParams.risk_tier ||
            card.extensions?.risk_level ||
            "low",
          disclosure: ext?.disclosure,
          inputSchema: ext?.input_schema || card.extensions?.input_schema,
        });
      }
    } else {
      options.push({
        skillId: card.name,
        agentName: card.name,
        displayName:
          capParams.display_name || card.extensions?.display_name || card.name,
        description: card.description,
        riskTier:
          capParams.risk_tier || card.extensions?.risk_level || "low",
        inputSchema: card.extensions?.input_schema,
      });
    }
  }
  return options;
}

export function ServicePicker() {
  const [services, setServices] = useState<ServiceOption[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [selected, setSelected] = useState<ServiceOption | null>(null);
  const [convId, setConvId] = useState<string | null>(null);
  const [turnResult, setTurnResult] =
    useState<ConversationTurnResponse | null>(null);
  const seenUpdateIdsRef = useRef<Set<number>>(new Set());

  useEffect(() => {
    fetchAgents()
      .then((cards) => {
        const opts = extractServiceOptions(cards);
        setServices(opts);
        if (opts.length > 0) {
          setSelected(opts[0]);
        }
      })
      .catch(() =>
        setError("Could not load approved services. Is the channel running?")
      )
      .finally(() => setLoading(false));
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

  async function ensureConvId(): Promise<string> {
    if (convId) return convId;
    const id = await createConversation();
    setConvId(id);
    return id;
  }

  const waitingForStaff = Boolean(
    turnResult?.approval_card &&
      turnResult.approval_card.required_steps.includes("staff") &&
      !isStepCompleted(turnResult.approval_card.completed_steps, "staff")
  );

  useEffect(() => {
    if (!convId || !waitingForStaff) return;
    const interval = setInterval(async () => {
      try {
        const updates = await fetchConversationUpdates(convId);
        for (const update of updates) {
          if (seenUpdateIdsRef.current.has(update.id)) continue;
          seenUpdateIdsRef.current.add(update.id);
          if (update.kind === "approval_executed" && update.payload.response) {
            setTurnResult(update.payload);
          }
        }
      } catch {
        // ignore transient poll errors
      }
    }, 2000);
    return () => clearInterval(interval);
  }, [convId, waitingForStaff]);

  if (loading) {
    return <p className="text-muted-foreground p-4">Loading services...</p>;
  }

  if (error) {
    return <p className="text-destructive p-4">{error}</p>;
  }

  return (
    <div className="space-y-6">
      <div>
        <h2 className="text-lg font-semibold">Banking Services</h2>
        <p className="text-sm text-muted-foreground">
          Choose a service below to complete your request directly
        </p>
      </div>
      <Separator />
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-6 items-start">
        <div className="lg:col-span-7 grid gap-4 sm:grid-cols-2">
          {services.map((svc) => {
            const badge = getServiceVerificationBadge(svc);
            const isSelected =
              selected?.agentName === svc.agentName &&
              selected?.skillId === svc.skillId;
            return (
              <Card
                key={`${svc.agentName}-${svc.skillId}`}
                className={`cursor-pointer transition-colors hover:bg-accent ${
                  isSelected ? "border-primary ring-1 ring-primary/30 bg-accent/30" : ""
                }`}
                onClick={() => {
                  setSelected(svc);
                  setTurnResult(null);
                }}
              >
                <CardHeader className="pb-2">
                  <div className="flex items-start justify-between gap-2">
                    <CardTitle className="text-base">{svc.displayName}</CardTitle>
                    <Badge variant={badge.variant} className="shrink-0 whitespace-nowrap">
                      {badge.label}
                    </Badge>
                  </div>
                </CardHeader>
                <CardContent>
                  <p className="text-sm text-muted-foreground">
                    {svc.description}
                  </p>
                </CardContent>
              </Card>
            );
          })}
        </div>

        <div className="lg:col-span-5">
          {selected ? (
            <Card>
              <CardHeader>
                <div className="flex items-center justify-between gap-2">
                  <CardTitle>{selected.displayName}</CardTitle>
                  <Badge variant={getServiceVerificationBadge(selected).variant}>
                    {getServiceVerificationBadge(selected).label}
                  </Badge>
                </div>
                <CardDescription>{selected.description}</CardDescription>
              </CardHeader>
              <CardContent>
                {turnResult ? (
                  <div className="space-y-4">
                    <div className="bg-muted rounded-lg p-4 text-sm whitespace-pre-wrap">
                      {turnResult.response}
                    </div>
                    {turnResult.approval_card &&
                      convId &&
                      turnResult.status !== "completed" &&
                      turnResult.status !== "failed" && (
                        <ApprovalCardView
                          convId={convId}
                          card={turnResult.approval_card}
                          onTurnUpdate={(updated) => setTurnResult(updated)}
                          onCardUpdate={(updatedCard) =>
                            setTurnResult((prev) =>
                              prev
                                ? {
                                    ...prev,
                                    approval_card: updatedCard,
                                  }
                                : prev
                            )
                          }
                          onSyncSeenUpdates={syncSeenUpdates}
                        />
                      )}
                    <Button
                      variant="outline"
                      onClick={() => setTurnResult(null)}
                      className="w-full"
                    >
                      Submit another request
                    </Button>
                  </div>
                ) : (
                  <SchemaForm
                    key={`${selected.agentName}-${selected.skillId}`}
                    service={selected}
                    ensureConvId={ensureConvId}
                    onResult={async (res) => {
                      if (convId) await syncSeenUpdates(convId);
                      setTurnResult(res);
                    }}
                  />
                )}
              </CardContent>
            </Card>
          ) : (
            <Card>
              <CardContent className="p-6 text-sm text-muted-foreground">
                Select a service on the left to begin.
              </CardContent>
            </Card>
          )}
        </div>
      </div>
    </div>
  );
}
