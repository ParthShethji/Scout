// Mock data for ?mock=1 — mirrors the design screens. Shared by all workspace screens; do not edit per screen.
import type {Credits, Wallet, NegotiationView, TaskSummary, TaskView, TimelineView, Watch} from './types';

const T = 'party-demo0001';
const at = (min: number) => new Date(Date.UTC(2026, 11, 5, 13, 30 + min)).toISOString();

export const tasks: TaskSummary[] = [
  {task_id: T, title: "Riya's birthday party", stage: 'source', status_text: 'Sat 7 pm · 3 sources', progress: 0.55, updated_at: at(8)},
  {task_id: 'task-groceries', title: 'Weekly groceries', stage: 'approve', status_text: 'Waiting for your approval', progress: 0.7, updated_at: at(-600)},
  {task_id: 'task-charger', title: 'Laptop charger', stage: 'done', status_text: 'Delivered · 2 Dec', progress: 1, updated_at: at(-3000)},
];

export const task: TaskView = {
  task_id: T, buyer_id: 'demo-buyer', title: "Riya's birthday party",
  request_text: 'Birthday party for 15 people this Saturday at 7 pm in Bangalore. Budget ₹6,000. Chocolate eggless cake, and some decorations.',
  created_at: at(0), stage: 'source',
  budget: {total_paise: 600000, committed_paise: 229300, remaining_paise: 370700, by_source: {local: 205000, quick_commerce: 24300, ecommerce: 0}},
  settings: {approval_mode: 'approve_final', payment_mode: 'test', real_available: false, real_unavailable_reason: 'Payment method not chosen'},
  groups: [
    {source: 'local', lines: [{
      line_id: T + '-cake', title: '1.5 kg chocolate cake · eggless', detail: 'Deliver Sat by 6 pm · “Happy Birthday Riya”',
      status: 'agreed', budget_share_paise: 240000,
      seller: {name: 'Crumbs & Co.', agent_id: 'crumbs', verified: true},
      quote_paise: 240000, agreed_paise: 205000, deal_id: 'deal-demo', thread_id: 'thread-demo'}]},
    {source: 'quick_commerce', provider: 'zepto', lines: [
      {line_id: T + '-decorations', title: 'Decorations', optional: false, budget_share_paise: 57600, planned_paise: 24300, within_budget: true, searched: true,
        picks: [
          {phrase: 'balloons', title: 'Party Balloons', product_variant_id: 'pv-balloons', store_product_id: 'sp-balloons', quantity: 2, unit_price_paise: 9900, in_cart: true,
            provider: 'zepto', reason: 'Cheapest 10-pack that fits the party size; 4.6 stars on Zepto.',
            alternatives: [{provider: 'instamart', title: 'Party Balloons (pack of 10)', unit_price_paise: 11500}]},
          {phrase: 'candles', title: 'Candles', product_variant_id: 'pv-candles', store_product_id: 'sp-candles', quantity: 1, unit_price_paise: 4500, in_cart: true,
            provider: 'zepto', reason: 'Matches the eggless-cake request; the only candle pack under the line budget.',
            alternatives: [{provider: 'instamart', title: 'Birthday Candles', unit_price_paise: 4200}]},
          {phrase: 'streamers', title: 'Metallic Streamers', product_variant_id: 'pv-streamers', store_product_id: 'sp-streamers', quantity: 1, unit_price_paise: 6800, in_cart: false,
            provider: 'instamart', reason: 'Zepto has none in stock; Instamart delivers in 12 minutes.', alternatives: []}],
        misses: [{phrase: 'banner', reason: 'no_match'}, {phrase: 'party poppers', reason: 'over_budget'}]},
      {line_id: T + '-snacks', title: 'Snacks & drinks', optional: true, budget_share_paise: 126000, planned_paise: null, within_budget: true, searched: false, picks: [], misses: []}],
      cart: {provider: 'zepto', store_label: 'Demo store', subtotal_paise: 24300, cart_hash: '9f3a…c21e',
        fees_note: 'Fees and delivery charges are confirmed only by Zepto at checkout.',
        items: [
          {product_variant_id: 'pv-balloons', store_product_id: 'sp-balloons', name: 'Party Balloons', quantity: 2, unit_price_paise: 9900},
          {product_variant_id: 'pv-candles', store_product_id: 'sp-candles', name: 'Candles', quantity: 1, unit_price_paise: 4500}],
        compare: [{provider: 'instamart', subtotal_paise: 26800}]}},
    {source: 'ecommerce', lines: [], available: true},
  ],
  lines: [
    {line_id: T + '-cake', title: '1.5 kg chocolate cake · eggless', tier: 'local', provider: 'scout',
      reason: 'Only Scout seller with an eggless 1.5 kg slot on Saturday; negotiated from ₹2,400 to ₹2,050.'},
    {line_id: T + '-decorations', title: 'Decorations', tier: 'quick', provider: 'zepto',
      reason: 'Balloons and candles are in stock at Zepto within the line budget.'},
    {line_id: T + '-streamers', title: 'Metallic streamers', tier: 'quick', provider: 'instamart',
      reason: 'Out of stock at Zepto; Instamart has them.'},
    {line_id: T + '-banner', title: '“Happy Birthday” banner', tier: 'ecommerce', provider: 'shopify', quantity: 1, unit_price_paise: 34900,
      reason: 'Ships in 2 days, so it arrives before Saturday; best-reviewed of three Shopify stores.'},
    {line_id: T + '-lights', title: 'LED fairy lights', tier: 'ecommerce', provider: 'shopify', quantity: 1, unit_price_paise: 52900, reconnect: true,
      reason: 'Needs a fresh Shopify connection before Scout can check stock.'}],
  agent: {planner: 'model', negotiator: 'rules'},
  approval: {
    request_id: 'apr_demo', status: 'pending', mode: 'approve_final', payment_mode: 'test',
    components: [
      {scope: 'cake_deal', title: 'Cake from Crumbs & Co.', detail: '1.5 kg chocolate, eggless · Sat 5–6 pm', total_paise: 205000,
        payment: {kind: 'scout_seller', payee: 'Crumbs & Co. (Scout seller)', amount_inr_paise: 205000, amount_usd_cents: 2412, fee_usd_cents: 24}},
      {scope: 'zepto_cart', title: 'Zepto cart', detail: 'Balloons ×2, candles ×1', total_paise: 24300,
        payment: {kind: 'store', payee: 'Zepto (sandbox stand-in)', amount_inr_paise: 24300, amount_usd_cents: 286, fee_usd_cents: 3}}],
    total_paise: 229300, budget_remaining_after_paise: 370700, expires_at: at(18), escalated: false, escalation_reason: null},
  receipts: [], next_actions: ['approve'],
};

export const negotiation: NegotiationView = {
  task_id: T, line_id: T + '-cake', title: '1.5 kg chocolate cake, eggless', detail: '“Happy Birthday Riya” · 15 guests · deliver Sat 5–6 pm',
  status: 'agreed', first_quote_paise: 240000, agreed_paise: 205000, saved_paise: 35000,
  sellers: [
    {name: 'Crumbs & Co.', agent_id: 'crumbs', status: 'chosen', reason: null, checks: ['Verified seller agent', 'Eggless', 'Message', 'Sat slot']},
    {name: 'Sugar Rush Bakery', agent_id: 'sugar-rush', status: 'rejected', reason: 'seller is not in the agent registry', checks: []}],
  offers: [
    {by: 'seller', price_paise: 240000, at: at(3), agreed: false}, {by: 'buyer', price_paise: 180000, at: at(4), agreed: false},
    {by: 'seller', price_paise: 220000, at: at(4), agreed: false}, {by: 'buyer', price_paise: 200000, at: at(5), agreed: false},
    {by: 'seller', price_paise: 205000, at: at(5), agreed: true}],
  messages: [
    {role: 'seller', text: 'Chocolate, eggless, 1.5 kg with message — ₹2,400. Saturday 5–6 pm is open.', offer_paise: 240000, at: at(3), blocked: false, link: null},
    {role: 'buyer', text: 'We can do ₹1,800 for the same spec and slot.', offer_paise: 180000, at: at(4), blocked: false, link: null},
    {role: 'seller', text: 'Best I can do is ₹2,200.', offer_paise: 220000, at: at(4), blocked: false, link: null},
    {role: 'system', text: 'Blocked: an offer above your per-item cap', offer_paise: null, at: at(4), blocked: true, link: null},
    {role: 'buyer', text: '₹2,000 and we confirm now.', offer_paise: 200000, at: at(5), blocked: false, link: null},
    {role: 'seller', text: "Meet at ₹2,050 and it's yours.", offer_paise: 205000, at: at(5), blocked: false, link: null}],
  can_negotiate: false, can_accept: false, deal_id: 'deal-demo',
};

export const timeline: TimelineView = {
  task_id: T,
  events: [
    {event_id: 'e1', at: at(2), kind: 'plan.created', title: 'Plan made', detail: 'Cake from a local seller, decorations from quick commerce', tone: 'ok', category: 'step', links: []},
    {event_id: 'e2', at: at(2), kind: 'identity.rejected', title: 'Sugar Rush Bakery rejected', detail: 'seller is not in the agent registry', tone: 'refused', category: 'check', links: []},
    {event_id: 'e4', at: at(4), kind: 'policy.refused', title: 'Over-cap payment refused', detail: 'Above your per-item cap — no money moved', tone: 'refused', category: 'check', links: []},
    {event_id: 'e5', at: at(5), kind: 'deal.agreed', title: 'Deal agreed at ₹2,050', detail: 'After 4 rounds · saved ₹350', tone: 'ok', category: 'step', links: []},
    {event_id: 'e6', at: at(8), kind: 'approval.approved', title: 'You approved ₹2,293', detail: 'Cake + Zepto cart · fingerprint 9f3a…c21e', tone: 'ok', category: 'check', links: []},
    {event_id: 'e7', at: at(8), kind: 'settlement.held', title: '₹2,050 charged by Stripe (sandbox)', detail: 'To Crumbs & Co. · $24.12 + $0.24 Scout fee', tone: 'ok', category: 'money',
      links: [{label: 'Stripe payment', url: 'https://dashboard.stripe.com/test/payments/pi_3Demo0000000000000000001'}]},
    {event_id: 'e8', at: at(8), kind: 'zepto.receipt', title: 'Zepto order — dry run', detail: 'Test mode · order not placed', tone: 'pending', category: 'step', links: []},
    {event_id: 'e9', at: at(9), kind: 'stripe.declined', title: 'Zepto stand-in payment declined (sandbox)', detail: 'Card declined: insufficient funds. Nothing was charged.', tone: 'refused', category: 'money',
      links: [{label: 'Stripe payment', url: 'https://dashboard.stripe.com/test/payments/pi_3Demo0000000000000000002'}]}],
  money: {in_escrow_paise: 0, paid_out_paise: 205000, refunded_paise: 0},
};

export const wallet: Wallet = {balance_paise: 120000, currency: 'INR', min_topup_paise: 10000, max_topup_paise: 1000000};
export const credits: Credits = {balance: 42, plan: 'free'};

export const watches: Watch[] = [
  {watch_id: 'w1', phrase: 'Sony WH-1000XM5 headphones', provider: 'shopify', target_price_paise: 2400000, restock: false, status: 'watching', last_checked_at: at(6)},
  {watch_id: 'w2', phrase: 'Amul butter 500 g', provider: 'zepto', restock: true, status: 'hit', last_checked_at: at(7)},
  {watch_id: 'w3', phrase: 'Lego Botanical Orchid', provider: 'instamart', target_price_paise: 349900, restock: true, status: 'stopped', last_checked_at: at(-400)},
];
