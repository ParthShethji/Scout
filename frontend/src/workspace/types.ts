// Day 4 task workspace contract. Source of truth for field names (see docs/day4-task-api.md).
// Money: integer paise.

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

export interface Seller { name: string; agent_id: string | null; verified: boolean }

export interface LocalLine {
  line_id: string; title: string; detail: string; status: LocalStatus; budget_share_paise: number;
  seller: Seller | null; quote_paise: number | null; agreed_paise: number | null;
  deal_id: string | null; thread_id: string | null;
}

export type Tier = 'quick' | 'ecommerce' | 'local';
export type Provider = 'zepto' | 'instamart' | 'shopify' | 'scout';

/** One planned line of the task, whichever tier serves it. `reason` is the "why this pick" text. */
export interface TaskLine {
  line_id: string; title: string; tier: Tier; provider: Provider;
  reason?: string; reconnect?: boolean;
  // Display extras for online-store lines (not part of the shared contract above).
  quantity?: number; unit_price_paise?: number | null;
}
export interface AgentInfo { planner: 'model' | 'template'; negotiator: 'model' | 'rules' | null }

/** The same item at the other quick-commerce store, for item-level comparison. */
export interface PickAlternative { provider: 'zepto' | 'instamart'; title: string; unit_price_paise: number | null }
export interface Pick {
  phrase: string; title: string; product_variant_id: string; store_product_id: string;
  quantity: number; unit_price_paise: number | null; in_cart: boolean;
  provider?: 'zepto' | 'instamart'; reason?: string; alternatives?: PickAlternative[];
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
export interface EcommerceGroup { source: 'ecommerce'; lines: []; available: boolean }
export type Group = LocalGroup | QuickGroup | EcommerceGroup;

export interface Payment {
  kind: 'store' | 'scout_seller'; payee: string; amount_inr_paise: number;
  /** Connect payout mode: a USD destination charge plus Scout's application fee. */
  amount_usd_cents?: number; fee_usd_cents?: number;
  /** Ledger payout mode: an INR charge to Scout; Scout's fee comes out of it and the payee's payout is pending. */
  currency?: 'inr'; fee_inr_paise?: number; payee_net_inr_paise?: number; payout?: 'pending';
}
export interface ApprovalComponent { scope: 'cake_deal' | 'zepto_cart' | string; title: string; detail: string; total_paise: number; payment: Payment }
export interface Approval {
  request_id: string; status: 'pending' | 'approved' | 'rejected' | 'expired' | 'used';
  mode: ApprovalMode; payment_mode: PaymentMode; components: ApprovalComponent[];
  total_paise: number; budget_remaining_after_paise: number | null; expires_at: string; escalated: boolean;
  escalation_reason: string | null;
}

export interface Receipt {
  kind: 'store' | 'scout_seller'; payment_intent_id: string;
  status: string; // 'succeeded' | 'declined' | 'processing' ...
  decline_reason?: string;
  dashboard_url: string; // https://dashboard.stripe.com/test/...
  /** Ledger payout mode only: the recorded split. The payee's payout is pending; never paid out yet. */
  currency?: 'inr'; gross_paise?: number; fee_paise?: number; net_paise?: number; payee_name?: string;
  payout_status?: 'pending' | 'reversed';
  summary?: string; // "Paid ₹X to Scout · ₹Y to {payee} (payout pending) · Scout fee ₹Z"
}

export interface Wallet { balance_paise: number; currency: 'INR'; min_topup_paise: number; max_topup_paise: number }
export interface Credits { balance: number; plan: 'free' | 'plus' }
export interface Watch {
  watch_id: string; phrase: string; provider: Provider; target_price_paise?: number; restock: boolean;
  status: 'watching' | 'paused_no_credits' | 'hit_pending' | 'hit' | 'stopped' | 'error'; last_checked_at: string; task_id?: string;
}

export interface TaskView {
  task_id: string; buyer_id: string; title: string; request_text: string; created_at: string;
  stage: Stage; budget: Budget; settings: Settings; groups: Group[];
  lines: TaskLine[]; agent: AgentInfo;
  approval: Approval | null; receipts: Receipt[]; next_actions: NextAction[];
  /** Autopilot run (SCOUT_AUTOPILOT): null/absent when the task is driven step by step. */
  autopilot?: AutopilotRun | null; summary?: AutopilotSummary;
}
export interface AutopilotRun {
  status: 'running' | 'awaiting_approval' | 'done' | 'stopped';
  step: {step: string; line_id?: string} | null; reason: string | null;
}
export interface AutopilotSummary {
  bought: {title: string; merchant: string | null; amount_paise: number; kind: 'deal' | 'store'}[];
  skipped: {title: string; reason: string}[]; total_paise: number; charged_by: string;
}

export interface SellerChecked {
  name: string; agent_id: string | null; status: 'chosen' | 'rejected' | 'considered'; reason: string | null; checks: string[];
  verified?: boolean;
}
export interface OfferStep { by: 'seller' | 'buyer'; price_paise: number; at: string; agreed: boolean }
export interface Message { role: 'seller' | 'buyer' | 'system'; text: string; offer_paise: number | null; at: string; blocked: boolean; link: string | null }
export interface NegotiationView {
  task_id: string; line_id: string; title: string; detail: string; status: LocalStatus;
  sellers: SellerChecked[];
  first_quote_paise: number | null; agreed_paise: number | null; saved_paise: number | null;
  offers: OfferStep[]; messages: Message[]; can_negotiate: boolean; can_accept: boolean; deal_id: string | null;
}

export interface TimelineLink { label: string; url: string }
export interface TimelineEvent {
  event_id: string; at: string; kind: string; title: string; detail: string;
  tone: 'ok' | 'refused' | 'held' | 'pending'; category: 'money' | 'check' | 'step'; links: TimelineLink[];
}
export interface TimelineView {
  task_id: string; events: TimelineEvent[];
  money: { line_id?: string | null; in_escrow_paise: number; paid_out_paise: number; refunded_paise: number };
}
