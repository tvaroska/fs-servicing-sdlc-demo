import type { ApprovalCard } from "@/lib/types";

export function formatTimestamp(isoOrEpoch: string | number): string {
  const d =
    typeof isoOrEpoch === "number"
      ? new Date(isoOrEpoch * 1000)
      : new Date(isoOrEpoch);
  if (Number.isNaN(d.getTime())) return String(isoOrEpoch);
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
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

const HANDLE_LABELS: Record<string, string> = {
  "acc-1001": "checking ending 1001",
  "acc-1002": "savings ending 1002",
  "acc-2001": "checking ending 2001",
  "acc-2002": "savings ending 2002",
  "acc-3001": "checking ending 3001",
  "acc-3002": "savings ending 3002",
  tok_cc_4821: "credit card ending 4821",
  tok_deb_1001: "debit card ending 1001",
  tok_deb_2001: "debit card ending 2001",
  tok_deb_3001: "debit card ending 3001",
  checking_1001: "checking ending 1001",
  savings_1002: "savings ending 1002",
  checking_2001: "checking ending 2001",
  savings_2002: "savings ending 2002",
};

export function formatCustomerFieldLabel(key: string): string {
  if (FIELD_LABELS[key]) return FIELD_LABELS[key];
  return key
    .replace(/_/g, " ")
    .replace(/\b\w/g, (ch) => ch.toUpperCase());
}

export function formatCustomerFieldValue(key: string, value: unknown): string {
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
  const mapped = HANDLE_LABELS[raw.toLowerCase()];
  if (mapped) return mapped;
  if (raw.toLowerCase().startsWith("acc-") && raw.length >= 8) {
    return `account ending ${raw.slice(-4)}`;
  }
  if (raw.toLowerCase().startsWith("tok_cc_")) {
    return `credit card ending ${raw.slice(-4)}`;
  }
  if (raw.toLowerCase().startsWith("tok_deb_")) {
    return `debit card ending ${raw.slice(-4)}`;
  }
  if (key === "account_type" || key === "reason") {
    return raw.charAt(0).toUpperCase() + raw.slice(1);
  }
  return raw;
}

const DEFAULT_SAVINGS_DISCLOSURE_LINES = [
  "Annual Percentage Yield (APY): 3.75% APY on all balances (variable rate, compounded monthly).",
  "Minimum Opening Deposit: $25.00 transferred from a linked Springfield Savings checking account.",
  "Monthly Maintenance Fee: $0.00 (no minimum ongoing balance required).",
  "Member FDIC (fictional community bank showcase).",
];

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
  if (card.disclosure === "savings-v1") {
    return DEFAULT_SAVINGS_DISCLOSURE_LINES;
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
