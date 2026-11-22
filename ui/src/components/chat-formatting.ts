import type { ApprovalCard, Customer } from "@/lib/types";

export function formatTimestamp(isoOrEpoch: string | number): string {
  const d =
    typeof isoOrEpoch === "number"
      ? new Date(isoOrEpoch * 1000)
      : new Date(isoOrEpoch);
  if (Number.isNaN(d.getTime())) return String(isoOrEpoch);
  return d.toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

export const ACTION_TITLES: Record<string, string> = {
  freeze_card: "Freeze Card",
  replace_card: "Replace Card",
  open_account: "Open Savings Account",
  address_change: "Update Home Address",
  mail_hold: "Hold Mail",
  close_account: "Close Account",
};

const FIELD_LABELS: Record<string, string> = {
  account: "Account to close",
  account_id: "Account to close",
  payout_account: "Transfer payout to",
  payout_account_id: "Transfer payout to",
  funding_account: "From account",
  funding_account_id: "From account",
  initial_deposit: "Opening deposit",
  amount: "Balance to transfer",
  balance: "Account balance",
  account_type: "Account type",
  reason: "Reason",
  card_token: "Card on file",
  street: "Street address",
  city: "City",
  state: "State",
  zip_code: "ZIP code",
  zip: "ZIP code",
  update_mailing: "Update mailing address",
  replace_mailing: "Update mailing address",
  mailing_address: "Delivery address",
  start_date: "Hold start date",
  end_date: "Hold end date",
  days: "Hold duration",
  transfer_amount: "Transfer amount",
};

export function buildCustomerHandleLabels(
  customer: Customer | null | undefined,
  display?: Record<string, unknown>
): Record<string, string> {
  const labels: Record<string, string> = {};
  if (customer) {
    for (const acc of customer.accounts ?? []) {
      const accId = acc.account_id.trim();
      const last4 = accId.slice(-4);
      const kind = acc.type.trim().toLowerCase() || "account";
      const label = `${kind} ending ${last4}`;
      labels[accId.toLowerCase()] = label;
      labels[`${kind}_${last4}`.toLowerCase()] = label;
      if (acc.debit_card_token) {
        const cardTok = acc.debit_card_token.trim();
        labels[cardTok.toLowerCase()] = `debit card ending ${cardTok.slice(-4)}`;
      }
    }
    for (const card of customer.cards ?? []) {
      const cardId = card.card_id.trim();
      const last4 = card.last4 || cardId.slice(-4);
      const kind = card.type.trim().toLowerCase() || "card";
      labels[cardId.toLowerCase()] = `${kind} card ending ${last4}`;
    }
  }
  if (display && typeof display.account_handles === "object" && display.account_handles !== null) {
    for (const [key, val] of Object.entries(
      display.account_handles as Record<string, unknown>
    )) {
      if (typeof val === "string" && val.trim()) {
        labels[key.toLowerCase()] = val.trim();
      }
    }
  }
  return labels;
}

export function formatCustomerFieldLabel(key: string): string {
  if (FIELD_LABELS[key]) return FIELD_LABELS[key];
  return key
    .replace(/_/g, " ")
    .replace(/\b\w/g, (ch) => ch.toUpperCase());
}

export function formatCustomerFieldValue(
  key: string,
  value: unknown,
  handleLabels?: Record<string, string>
): string {
  if (typeof value === "boolean") {
    return value ? "Yes" : "No";
  }
  if (
    (key === "initial_deposit" ||
      key === "transfer_amount" ||
      key === "amount" ||
      key === "balance") &&
    (typeof value === "number" ||
      (typeof value === "string" && !Number.isNaN(Number(value))))
  ) {
    return `$${Number(value).toLocaleString("en-US", {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    })}`;
  }
  if (key === "days" && (typeof value === "number" || typeof value === "string")) {
    return `${Math.round(Number(value))} days`;
  }
  const raw = String(value ?? "");
  const lower = raw.toLowerCase();
  const mapped = handleLabels?.[lower];
  if (mapped) return mapped;
  if (lower.startsWith("acc-") && raw.length >= 8) {
    return `account ending ${raw.slice(-4)}`;
  }
  if (lower.startsWith("tok_cc_")) {
    return `credit card ending ${raw.slice(-4)}`;
  }
  if (lower.startsWith("tok_deb_")) {
    return `debit card ending ${raw.slice(-4)}`;
  }
  if (key === "account_type" || key === "reason") {
    return raw.charAt(0).toUpperCase() + raw.slice(1);
  }
  return raw;
}

export function extractDisclosureLines(card: ApprovalCard): string[] {
  const rawFromDisplay =
    typeof card.display?.disclosure === "string" ? card.display.disclosure : "";
  if (rawFromDisplay.trim()) {
    return rawFromDisplay
      .split("\n")
      .map((line) =>
        line
          .replace(/^[-*#]\s*/, "")
          .replace(/`/g, "")
          .replace(/\*\*/g, "")
          .trim()
      )
      .filter((line) => line.length > 0 && !line.startsWith("Springfield Savings"))
      .slice(0, 4);
  }
  return card.disclosure ? [card.disclosure] : [];
}

export function cleanCustomerMessageText(text: string): string {
  return text
    .replace(/\s*\(Receipt\s+rcpt_[A-Za-z0-9_]+\)/g, "")
    .replace(/,\s*Receipt\s+rcpt_[A-Za-z0-9_]+/g, "")
    .replace(/;\s*Receipt\s+rcpt_[A-Za-z0-9_]+/g, "")
    .replace(/\n*Please review and approve [a-z_ ]+\.?$/i, "")
    .trim();
}
