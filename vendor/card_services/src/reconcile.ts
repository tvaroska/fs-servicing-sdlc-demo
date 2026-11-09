import type { CardStore, VendorCallRecord, VendorCardRecord } from "./store.js";

export interface VendorReconciliationReport {
  vendor: string;
  cards: VendorCardRecord[];
  calls: VendorCallRecord[];
}

export function buildReconciliationReport(store: CardStore): VendorReconciliationReport {
  return {
    vendor: "card_services",
    cards: store.listCards(),
    calls: store.listCalls(),
  };
}
