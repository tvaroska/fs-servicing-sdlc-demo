"use client";

import { useState, useRef, useEffect } from "react";
import { useAuth } from "@/lib/auth-context";
import { sendChat, submitForm } from "@/lib/api";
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
import { Badge } from "@/components/ui/badge";
import {
  isInternalSchemaField,
  type ApprovalForm,
  type ChatMessage,
  type SchemaProperty,
} from "@/lib/types";

export function ChatPanel() {
  const { customer } = useAuth();
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [input, setInput] = useState("");
  const [sending, setSending] = useState(false);
  const [taskId, setTaskId] = useState<string | null>(null);
  const bottomRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages]);

  async function handleSend(e: React.FormEvent) {
    e.preventDefault();
    if (!input.trim() || !customer || sending) return;

    const text = input.trim();
    setInput("");
    setMessages((prev) => [...prev, { role: "user", text }]);
    setSending(true);

    try {
      const data = await sendChat(customer.username, text, taskId);
      setTaskId(data.task_id);
      setMessages((prev) => [
        ...prev,
        {
          role: "agent",
          text: data.response,
          approval_form: data.approval_form,
        },
      ]);
    } catch {
      setMessages((prev) => [
        ...prev,
        {
          role: "agent",
          text: "Sorry, something went wrong. Please try again.",
        },
      ]);
    } finally {
      setSending(false);
    }
  }

  async function handleApprove(
    form: ApprovalForm,
    editedData: Record<string, unknown>
  ) {
    if (!customer) return;
    setSending(true);

    setMessages((prev) => [
      ...prev,
      { role: "user", text: `Approved: ${form.agent_name}` },
    ]);

    try {
      const response = await submitForm(
        customer.username,
        form.workflow_type,
        editedData
      );
      setMessages((prev) => [...prev, { role: "agent", text: response }]);
    } catch {
      setMessages((prev) => [
        ...prev,
        {
          role: "agent",
          text: "Sorry, something went wrong. Please try again.",
        },
      ]);
    } finally {
      setSending(false);
    }
  }

  function handleCancel() {
    setMessages((prev) => [
      ...prev,
      { role: "user", text: "Request cancelled." },
    ]);
  }

  return (
    <div className="flex flex-col h-full">
      <div className="flex-1 overflow-y-auto p-4 space-y-4">
        {messages.length === 0 && (
          <div className="text-center text-muted-foreground mt-20">
            <p className="text-lg font-medium text-foreground">
              How can we help you today?
            </p>
            <p className="text-sm mt-1">
              Type a request like &quot;I need to change my address&quot; or
              &quot;Put a hold on my mail&quot;
            </p>
          </div>
        )}
        {messages.map((msg, i) => (
          <div
            key={i}
            className={`flex ${msg.role === "user" ? "justify-end" : "justify-start"}`}
          >
            <div
              className={`max-w-[75%] rounded-lg px-4 py-2.5 text-sm whitespace-pre-wrap ${
                msg.role === "user"
                  ? "bg-primary text-primary-foreground"
                  : "bg-card border text-foreground shadow-2xs"
              }`}
            >
              {msg.text}
              {msg.approval_form && (
                <ApprovalFormCard
                  form={msg.approval_form}
                  onApprove={handleApprove}
                  onCancel={handleCancel}
                  disabled={sending}
                />
              )}
            </div>
          </div>
        ))}
        {sending && (
          <div className="flex justify-start">
            <div className="bg-card border rounded-lg px-4 py-2.5 text-sm text-muted-foreground">
              Thinking...
            </div>
          </div>
        )}
        <div ref={bottomRef} />
      </div>
      <div className="border-t bg-card p-4">
        <form onSubmit={handleSend} className="flex gap-2">
          <Input
            value={input}
            onChange={(e) => setInput(e.target.value)}
            placeholder="Type your request..."
            disabled={sending}
            className="flex-1 bg-background"
          />
          <Button type="submit" disabled={sending || !input.trim()}>
            Send
          </Button>
        </form>
      </div>
    </div>
  );
}

function ApprovalFormCard({
  form,
  onApprove,
  onCancel,
  disabled,
}: {
  form: ApprovalForm;
  onApprove: (form: ApprovalForm, data: Record<string, unknown>) => void;
  onCancel: () => void;
  disabled: boolean;
}) {
  const schema = form.input_schema;
  const [values, setValues] = useState<Record<string, string>>(() => {
    const initial: Record<string, string> = {};
    for (const [key, val] of Object.entries(form.extracted_data)) {
      const prop = schema?.properties?.[key];
      if (isInternalSchemaField(key, prop)) continue;
      initial[key] = String(val ?? "");
    }
    return initial;
  });
  const [submitted, setSubmitted] = useState(false);

  if (submitted) return null;

  const fields = Object.entries(schema?.properties ?? {}).filter(
    ([key, prop]) => !isInternalSchemaField(key, prop)
  );

  function setValue(key: string, val: string) {
    setValues((prev) => ({ ...prev, [key]: val }));
  }

  function handleApprove() {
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
    setSubmitted(true);
    onApprove(form, data);
  }

  function handleCancel() {
    setSubmitted(true);
    onCancel();
  }

  return (
    <div className="mt-3 border rounded-lg p-4 bg-background space-y-3">
      <div className="flex items-center justify-between">
        <span className="font-medium text-foreground">{form.agent_name}</span>
        <Badge variant="destructive">Requires Approval</Badge>
      </div>
      <p className="text-xs text-muted-foreground">
        Please review the details below and approve or cancel.
      </p>
      {fields.map(([key, prop]: [string, SchemaProperty]) => {
        const label = prop.description || key;

        if (prop.enum) {
          return (
            <div key={key} className="space-y-1">
              <Label className="text-xs">{label}</Label>
              <Select
                value={values[key] || ""}
                onValueChange={(v) => {
                  if (v) setValue(key, v);
                }}
              >
                <SelectTrigger className="h-8 text-xs bg-card">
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
          <div key={key} className="space-y-1">
            <Label className="text-xs">{label}</Label>
            <Input
              type={
                prop.type === "number" || prop.type === "integer"
                  ? "number"
                  : "text"
              }
              value={values[key] || ""}
              onChange={(e) => setValue(key, e.target.value)}
              className="h-8 text-xs bg-card"
              min={prop.minimum}
            />
          </div>
        );
      })}
      <div className="flex gap-2 pt-1">
        <Button
          size="sm"
          onClick={handleApprove}
          disabled={disabled}
          className="flex-1"
        >
          Approve
        </Button>
        <Button
          size="sm"
          variant="outline"
          onClick={handleCancel}
          disabled={disabled}
          className="flex-1"
        >
          Cancel
        </Button>
      </div>
    </div>
  );
}
