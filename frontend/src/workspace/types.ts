// Day 4 task workspace contract. Source of truth for field names (see docs/day4-task-api.md).
// Money: integer paise. USDC: integer units (6 decimals).

export type Source = 'local' | 'quick_commerce' | 'ecommerce';
export type Stage = 'plan' | 'source' | 'approve' | 'pay' | 'deliver' | 'done';
export type ApprovalMode = 'approve_each' | 'approve_final' | 'trusted_within_limits';
export type PaymentMode = 'test' | 'real';
export type LocalStatus = 'planned' | 'sourcing' | 'negotiating' | 'agreed' | 'held' | 'released' | 'refunded' | 'disputed';
export type NextAction = 'source_local' | 'fill_cart' | 'request_approval' | 'approve' | 'execute' | 'confirm_delivery' | 'dispute';

export interface TaskSummary {
  task_id: string; title: string; stage: Stage; status_text: string; progress: number; updated_at: string;
}

export interface Budget {
  total_paise: number; committed_paise: number; remaining_paise: number;
  by_source: Record<Source, number>;
}

export interface Settings {
  approval_mode: ApprovalMode; payment_mode: PaymentMode;
  real_available: boolean; real_unavailable_reason: string | null;
}

export interface Seller { name: string; agent_id: string | null; verified: boolean; registration_url: string | null }

export interface LocalLine {
  line_id: string; title: string; detail: string; status: LocalStatus; budget_share_paise: number;
  seller: Seller | null; quote_paise: number | null; agreed_paise: number | null; usdc_units: number | null;
  deal_id: string | null; thread_id: string | null;
}

export interface Pick {
  phrase: string; title: string; product_variant_id: string; store_product_id: string;
  quantity: number; unit_price_paise: number | null; in_cart: boolean;
}
export interface Miss {
  phrase: string; reason: 'no_match' | 'over_budget' | 'out_of_stock' | 'quantity_limit' | 'skipped' | string;
  // present when a product was found but not carted (over_budget, quantity_limit)
  product_variant_id?: string; store_product_id?: string; title?: string; quantity?: number; unit_price_paise?: number | null;
}

export interface QuickLine {
  line_id: string; title: string; optional: boolean; budget_share_paise: number;
  planned_paise: number | null; within_budget: boolean; picks: Pick[]; misses: Miss[]; searched: boolean;
}

export interface CartItem { product_variant_id: string; store_product_id: string; name: string; quantity: number; unit_price_paise: number | null }
export interface Cart {
  provider: 'zepto'; store_label: string; items: CartItem[]; subtotal_paise: number | null;
  cart_hash: string; fees_note: string; delivery_note?: string | null; compare: { provider: string; subtotal_paise: number | null }[];
}

export interface LocalGroup { source: 'local'; lines: LocalLine[] }
export interface QuickGroup { source: 'quick_commerce'; provider: 'zepto'; lines: QuickLine[]; cart: Cart | null }
export interface EcommerceGroup { source: 'ecommerce'; lines: []; available: false }
export type Group = LocalGroup | QuickGroup | EcommerceGroup;

export interface ApprovalComponent { scope: 'cake_deal' | 'zepto_cart' | string; title: string; detail: string; total_paise: number; usdc_units: number | null }
export interface Approval {
  request_id: string; status: 'pending' | 'approved' | 'rejected' | 'expired' | 'used';
  mode: ApprovalMode; payment_mode: PaymentMode; components: ApprovalComponent[];
  total_paise: number; budget_remaining_after_paise: number | null; expires_at: string; escalated: boolean;
  escalation_reason: string | null;
}

export interface Receipt { provider: 'zepto'; mode: PaymentMode; order_placed: boolean; subtotal_paise: number; notice: string }

export interface TaskView {
  task_id: string; buyer_id: string; title: string; request_text: string; created_at: string;
  stage: Stage; budget: Budget; settings: Settings; groups: Group[];
  approval: Approval | null; receipts: Receipt[]; next_actions: NextAction[];
}

export interface SellerChecked {
  name: string; agent_id: string | null; status: 'chosen' | 'rejected' | 'considered'; reason: string | null; checks: string[];
  verified?: boolean; registration_url?: string | null;
}
export interface OfferStep { by: 'seller' | 'buyer'; price_paise: number; at: string; agreed: boolean }
export interface Message { role: 'seller' | 'buyer' | 'system'; text: string; offer_paise: number | null; at: string; blocked: boolean; link: string | null }
export interface NegotiationView {
  task_id: string; line_id: string; title: string; detail: string; status: LocalStatus;
  sellers: SellerChecked[]; quote_fee_usdc_units: number | null;
  first_quote_paise: number | null; agreed_paise: number | null; saved_paise: number | null; usdc_units: number | null;
  offers: OfferStep[]; messages: Message[]; can_negotiate: boolean; can_accept: boolean; deal_id: string | null;
}

export interface TimelineLink { label: 'HCS' | 'HashScan' | 'Registration'; url: string }
export interface TimelineEvent {
  event_id: string; at: string; kind: string; title: string; detail: string;
  tone: 'ok' | 'refused' | 'held' | 'pending'; category: 'money' | 'check' | 'step'; links: TimelineLink[];
}
export interface TimelineView {
  task_id: string; events: TimelineEvent[];
  money: { line_id?: string | null; in_escrow_paise: number; paid_out_paise: number; refunded_paise: number; quote_fees_usdc_units: number };
  topic: { id: string; url: string } | null;
}
