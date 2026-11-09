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
      .then((cards) => setServices(extractServiceOptions(cards)))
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

  if (selected) {
    return (
      <div className="max-w-lg mx-auto">
        <Button
          variant="ghost"
          size="sm"
          onClick={() => {
            setSelected(null);
            setTurnResult(null);
          }}
          className="mb-4"
        >
          &larr; Back to services
        </Button>
        <Card>
          <CardHeader>
            <CardTitle>{selected.displayName}</CardTitle>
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
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <div>
        <h2 className="text-lg font-semibold">Approved Servicing Catalog</h2>
        <p className="text-sm text-muted-foreground">
          Select an approved specialist service to submit a structured form
          (zero model calls)
        </p>
      </div>
      <Separator />
      <div className="grid gap-4 sm:grid-cols-2">
        {services.map((svc) => (
          <Card
            key={`${svc.agentName}-${svc.skillId}`}
            className="cursor-pointer transition-colors hover:bg-accent"
            onClick={() => setSelected(svc)}
          >
            <CardHeader className="pb-2">
              <div className="flex items-center justify-between">
                <CardTitle className="text-base">{svc.displayName}</CardTitle>
                <Badge
                  variant={
                    svc.riskTier === "high" || svc.riskTier === "critical"
                      ? "destructive"
                      : "secondary"
                  }
                >
                  {svc.riskTier}
                </Badge>
              </div>
            </CardHeader>
            <CardContent>
              <p className="text-sm text-muted-foreground">{svc.description}</p>
            </CardContent>
          </Card>
        ))}
      </div>
    </div>
  );
}
