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
        if (prop.default !== undefined) {
          initial[key] = String(prop.default);
          continue;
        }
        const handleKind =
          prop["x-customer-handle"] ||
          (key === "card_token"
            ? "card"
            : key === "account" ||
                key === "payout_account" ||
                key === "funding_account"
              ? "account"
              : undefined);
        if (
          handleKind === "card" &&
          customer?.cards &&
          customer.cards.length > 0
        ) {
          const c =
            customer.cards.find((item) => item.type === "credit") ||
            customer.cards[0];
          initial[key] = `${c.type} card ending ${c.last4}`;
        } else if (
          handleKind === "account" &&
          customer?.accounts &&
          customer.accounts.length > 0
        ) {
          const acc =
            key === "payout_account" && customer.accounts.length > 1
              ? customer.accounts[1]
              : customer.accounts[0];
          initial[key] = `${acc.type} ending ${acc.account_id.slice(-4)}`;
        }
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
        const label =
          key === "card_token"
            ? "Select card on file"
            : prop.description ||
              key
                .replace(/_/g, " ")
                .replace(/\b\w/g, (ch) => ch.toUpperCase());

        const handleKind =
          prop["x-customer-handle"] ||
          (key === "card_token"
            ? "card"
            : key === "account" ||
                key === "payout_account" ||
                key === "funding_account"
              ? "account"
              : undefined);

        if (handleKind === "card" && customer?.cards && customer.cards.length > 0) {
          const cardOptions = customer.cards.map((c) => ({
            value: `${c.type} card ending ${c.last4}`,
            label: `${c.type.charAt(0).toUpperCase() + c.type.slice(1)} card ending ${c.last4} (${c.status})`,
          }));
          const selectedCardLabel = cardOptions.find(
            (opt) => opt.value === values[key]
          )?.label;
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
                <SelectTrigger className="w-full">
                  <SelectValue placeholder="Select card on file">
                    {selectedCardLabel || "Select card on file"}
                  </SelectValue>
                </SelectTrigger>
                <SelectContent>
                  {cardOptions.map((opt) => (
                    <SelectItem key={opt.value} value={opt.value}>
                      {opt.label}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
          );
        }

        if (
          handleKind === "account" &&
          customer?.accounts &&
          customer.accounts.length > 0
        ) {
          const accountOptions = customer.accounts.map((acc) => {
            const last4 = acc.account_id.slice(-4);
            const handleVal = `${acc.type} ending ${last4}`;
            const balNum = Number(acc.balance);
            const balFormatted = Number.isNaN(balNum)
              ? String(acc.balance)
              : `$${balNum.toLocaleString("en-US", {
                  minimumFractionDigits: 2,
                  maximumFractionDigits: 2,
                })}`;
            return {
              value: handleVal,
              label: `${acc.type.charAt(0).toUpperCase() + acc.type.slice(1)} ending ${last4} (${balFormatted})`,
            };
          });
          const selectedAccountLabel = accountOptions.find(
            (opt) => opt.value === values[key]
          )?.label;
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
                <SelectTrigger className="w-full">
                  <SelectValue placeholder="Select account on file">
                    {selectedAccountLabel || "Select account on file"}
                  </SelectValue>
                </SelectTrigger>
                <SelectContent>
                  {accountOptions.map((opt) => (
                    <SelectItem key={opt.value} value={opt.value}>
                      {opt.label}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
          );
        }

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
          const visibleEnum = prop.enum.filter((opt) => opt !== "dormant");
          const humanKey = key.replace(/_/g, " ");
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
                  <SelectValue placeholder={`Select ${humanKey}`} />
                </SelectTrigger>
                <SelectContent>
                  {visibleEnum.map((opt) => {
                    const optLabel =
                      opt === "voluntary"
                        ? "Voluntary closure"
                        : opt === "fraud"
                          ? "Report fraud or unauthorized activity"
                          : opt.charAt(0).toUpperCase() + opt.slice(1);
                    return (
                      <SelectItem key={opt} value={opt}>
                        {optLabel}
                      </SelectItem>
                    );
                  })}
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
              placeholder={label}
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
