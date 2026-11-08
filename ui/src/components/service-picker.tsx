"use client";

import { useEffect, useState } from "react";
import { fetchAgents } from "@/lib/api";
import { SchemaForm } from "@/components/schema-form";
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
import type { AgentCard } from "@/lib/types";

export function ServicePicker() {
  const [agents, setAgents] = useState<AgentCard[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [selected, setSelected] = useState<AgentCard | null>(null);
  const [result, setResult] = useState<string | null>(null);

  useEffect(() => {
    fetchAgents()
      .then(setAgents)
      .catch(() => setError("Could not load services. Is the registry running?"))
      .finally(() => setLoading(false));
  }, []);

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
            setResult(null);
          }}
          className="mb-4"
        >
          &larr; Back to services
        </Button>
        <Card>
          <CardHeader>
            <CardTitle>
              {selected.extensions.display_name || selected.name}
            </CardTitle>
            <CardDescription>{selected.description}</CardDescription>
          </CardHeader>
          <CardContent>
            {result ? (
              <div className="space-y-4">
                <div className="bg-muted rounded-lg p-4 text-sm whitespace-pre-wrap">
                  {result}
                </div>
                <Button
                  variant="outline"
                  onClick={() => setResult(null)}
                  className="w-full"
                >
                  Submit another
                </Button>
              </div>
            ) : (
              <SchemaForm agent={selected} onResult={setResult} />
            )}
          </CardContent>
        </Card>
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <div>
        <h2 className="text-lg font-semibold">Available Services</h2>
        <p className="text-sm text-muted-foreground">
          Select a service to fill out its form
        </p>
      </div>
      <Separator />
      <div className="grid gap-4 sm:grid-cols-2">
        {agents.map((agent) => (
          <Card
            key={agent.name}
            className="cursor-pointer transition-colors hover:bg-accent"
            onClick={() => setSelected(agent)}
          >
            <CardHeader className="pb-2">
              <div className="flex items-center justify-between">
                <CardTitle className="text-base">
                  {agent.extensions.display_name || agent.name}
                </CardTitle>
                <Badge
                  variant={
                    agent.extensions.risk_level === "high"
                      ? "destructive"
                      : "secondary"
                  }
                >
                  {agent.extensions.risk_level || "low"}
                </Badge>
              </div>
            </CardHeader>
            <CardContent>
              <p className="text-sm text-muted-foreground">
                {agent.description}
              </p>
            </CardContent>
          </Card>
        ))}
      </div>
    </div>
  );
}
