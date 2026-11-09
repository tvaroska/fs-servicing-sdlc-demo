import fs from "node:fs";

export type CardStatus = "active" | "frozen" | "replaced" | "cancelled";

export interface VendorCardRecord {
  card_token: string;
  last4: string;
  card_type: "credit" | "debit";
  status: CardStatus;
  updated_at: string;
  replacement_address?: string;
}

export interface VendorCallRecord {
  vendor_call_id: string;
  skill: string;
  mode: "prepare" | "execute";
  card_token: string;
  status: CardStatus;
  receipt_id?: string;
  at: string;
}

const DEFAULT_CARDS: Record<string, VendorCardRecord> = {
  tok_cc_4821: {
    card_token: "tok_cc_4821",
    last4: "4821",
    card_type: "credit",
    status: "active",
    updated_at: "2026-03-01T00:00:00Z",
  },
  tok_deb_1001: {
    card_token: "tok_deb_1001",
    last4: "1001",
    card_type: "debit",
    status: "active",
    updated_at: "2026-03-01T00:00:00Z",
  },
};

export class CardStore {
  private cards: Map<string, VendorCardRecord>;
  private calls: VendorCallRecord[];
  private readonly filePath?: string;

  constructor(filePath?: string) {
    this.filePath = filePath || process.env.CARD_STORE_FILE;
    this.cards = new Map();
    this.calls = [];
    this.reset();
    if (this.filePath && fs.existsSync(this.filePath)) {
      this.loadFromFile(this.filePath);
    }
  }

  reset(): void {
    this.cards.clear();
    for (const [token, rec] of Object.entries(DEFAULT_CARDS)) {
      this.cards.set(token, { ...rec });
    }
    this.calls = [];
  }

  private loadFromFile(path: string): void {
    const raw = JSON.parse(fs.readFileSync(path, "utf-8")) as {
      cards?: Record<string, VendorCardRecord>;
      calls?: VendorCallRecord[];
    };
    if (raw.cards) {
      this.cards.clear();
      for (const [token, rec] of Object.entries(raw.cards)) {
        this.cards.set(token, { ...rec });
      }
    }
    if (Array.isArray(raw.calls)) {
      this.calls = [...raw.calls];
    }
  }

  private persist(): void {
    if (!this.filePath) {
      return;
    }
    const cardsObj: Record<string, VendorCardRecord> = {};
    for (const [token, rec] of this.cards.entries()) {
      cardsObj[token] = rec;
    }
    fs.writeFileSync(
      this.filePath,
      JSON.stringify({ cards: cardsObj, calls: this.calls }, null, 2),
      "utf-8",
    );
  }

  getCard(cardToken: string): VendorCardRecord | undefined {
    const rec = this.cards.get(cardToken);
    return rec ? { ...rec } : undefined;
  }

  freezeCard(cardToken: string, vendorCallId: string, receiptId: string, at: string): VendorCardRecord {
    const existing = this.cards.get(cardToken);
    if (!existing) {
      throw new Error(`Unknown card_token: ${cardToken}`);
    }
    const updated: VendorCardRecord = {
      ...existing,
      status: "frozen",
      updated_at: at,
    };
    this.cards.set(cardToken, updated);
    this.calls.push({
      vendor_call_id: vendorCallId,
      skill: "freeze_card",
      mode: "execute",
      card_token: cardToken,
      status: "frozen",
      receipt_id: receiptId,
      at,
    });
    this.persist();
    return { ...updated };
  }

  replaceCard(
    cardToken: string,
    mailingAddress: string,
    vendorCallId: string,
    receiptId: string,
    at: string,
  ): VendorCardRecord {
    const existing = this.cards.get(cardToken);
    if (!existing) {
      throw new Error(`Unknown card_token: ${cardToken}`);
    }
    const updated: VendorCardRecord = {
      ...existing,
      status: "replaced",
      replacement_address: mailingAddress,
      updated_at: at,
    };
    this.cards.set(cardToken, updated);
    this.calls.push({
      vendor_call_id: vendorCallId,
      skill: "replace_card",
      mode: "execute",
      card_token: cardToken,
      status: "replaced",
      receipt_id: receiptId,
      at,
    });
    this.persist();
    return { ...updated };
  }

  recordPrepare(cardToken: string, skill: string, vendorCallId: string, at: string): void {
    const existing = this.cards.get(cardToken);
    if (!existing) {
      throw new Error(`Unknown card_token: ${cardToken}`);
    }
    this.calls.push({
      vendor_call_id: vendorCallId,
      skill,
      mode: "prepare",
      card_token: cardToken,
      status: existing.status,
      at,
    });
    this.persist();
  }

  listCards(): VendorCardRecord[] {
    return Array.from(this.cards.values()).map((c) => ({ ...c }));
  }

  listCalls(): VendorCallRecord[] {
    return this.calls.map((c) => ({ ...c }));
  }
}
