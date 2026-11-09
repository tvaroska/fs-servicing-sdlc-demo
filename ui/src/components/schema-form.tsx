"use client";

import { useState } from "react";
import { useAuth } from "@/lib/auth-context";
import { submitServiceForm } from "@/lib/api";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  isInternalSchemaField,
  type ConversationTurnResponse,
} from "@/lib/types";
import type { ServiceOption } from "./service-picker";

interface SchemaFormProps {
  service: ServiceOption;
  ensureConvId: () => Promise<string>;
  onResult: (response: ConversationTurnResponse) => void;
}

export function SchemaForm({
  service,
  ensureConvId,
  onResult,
}: SchemaFormProps) {
  const schema = service.inputSchema;
  const { customer } = useAuth();
  const [values, setValues] = useState<Record<string, string>>(() => {
    const initial: Record<string, string> = {};
    if (schema) {
      for (const [key, prop] of Object.entries(schema.properties)) {
        if (isInternalSchemaField(key, prop)) continue;
        if (prop.default !== undefined) initial[key] = String(prop.default);
      }
    }
    return initial;
  });
  const [submitting, setSubmitting] = useState(false);

  if (!schema) {
    return <p className="text-muted-foreground">No form schema available.</p>;
  }

  const fields = Object.entries(schema.properties).filter(
    ([key, prop]) => !isInternalSchemaField(key, prop)
  );

  function setValue(key: string, val: string) {
    setValues((prev) => ({ ...prev, [key]: val }));
  }

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (!customer) return;
    setSubmitting(true);

    const data: Record<string, unknown> = {};
    for (const [key, prop] of fields) {
      const val = values[key];
      if (prop.type === "boolean") {
        data[key] = val === "true";
        continue;
      }
      if (!val) continue;
      data[key] =
        prop.type === "number" || prop.type === "integer" ? Number(val) : val;
    }

    try {
      const convId = await ensureConvId();
      const response = await submitServiceForm(convId, service.skillId, data);
      onResult(response);
    } catch {
      onResult({
        status: "failed",
        response: "Sorry, something went wrong. Please try again.",
      });
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <form onSubmit={handleSubmit} className="space-y-4">
      {service.disclosure && (
        <div className="rounded-md border border-amber-500/30 bg-amber-500/10 p-2.5 text-xs text-foreground">
          {service.disclosure}
        </div>
      )}
      {fields.map(([key, prop]) => {
        const required = schema.required?.includes(key) ?? false;
        const label = prop.description || key;

        if (prop.type === "boolean") {
          return (
            <div key={key} className="flex items-center gap-2.5 pt-1">
              <input
                id={key}
                type="checkbox"
                checked={values[key] === "true"}
                onChange={(e) => setValue(key, String(e.target.checked))}
                className="h-4 w-4 rounded border-border accent-primary"
              />
              <Label htmlFor={key}>{label}</Label>
            </div>
          );
        }

        if (prop.enum) {
          return (
            <div key={key} className="space-y-2">
              <Label>
                {label}
                {required && <span className="text-destructive ml-1">*</span>}
              </Label>
              <Select
                value={values[key] || ""}
                onValueChange={(v) => {
                  if (v) setValue(key, v);
                }}
                required={required}
              >
                <SelectTrigger>
                  <SelectValue placeholder={`Select ${key}`} />
                </SelectTrigger>
                <SelectContent>
                  {prop.enum.map((opt) => (
                    <SelectItem key={opt} value={opt}>
                      {opt}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
          );
        }

        return (
          <div key={key} className="space-y-2">
            <Label htmlFor={key}>
              {label}
              {required && <span className="text-destructive ml-1">*</span>}
            </Label>
            <Input
              id={key}
              type={
                prop.type === "number" || prop.type === "integer"
                  ? "number"
                  : prop.format === "date"
                    ? "date"
                    : "text"
              }
              value={values[key] || ""}
              onChange={(e) => setValue(key, e.target.value)}
              placeholder={prop.description}
              required={required}
              min={prop.minimum}
              pattern={prop.pattern}
            />
          </div>
        );
      })}
      <Button type="submit" disabled={submitting} className="w-full">
        {submitting ? "Submitting..." : "Submit Request"}
      </Button>
    </form>
  );
}
