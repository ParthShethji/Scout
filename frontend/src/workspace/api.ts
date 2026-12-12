// Typed client for /api/tasks (docs/day4-task-api.md). ?mock=1 answers from fixtures.ts.
import * as fx from './fixtures';
import type {ApprovalMode, Credits, Wallet, NegotiationView, PaymentMode, Provider, TaskSummary, TaskView, TimelineView, Watch} from './types';

export class ApiError extends Error {
  constructor(public code: string, message: string, public status: number) { super(message); }
}

export const MOCK = typeof location !== 'undefined' && new URLSearchParams(location.search).get('mock') === '1';

async function call<T>(path: string, method = 'GET', body?: unknown): Promise<T> {
  const r = await fetch('/api/tasks' + path, {method, headers: body === undefined ? {} : {'Content-Type': 'application/json'},
    body: body === undefined ? undefined : JSON.stringify(body)});
  const data = await r.json().catch(() => ({}));
  if (!r.ok) {
    const d = data?.detail;
    throw new ApiError(d?.code ?? 'error', d?.message ?? (typeof d === 'string' ? d : 'Something went wrong'), r.status);
  }
  return data as T;
}

const mock = <T,>(value: T) => new Promise<T>(res => setTimeout(() => res(structuredClone(value)), 150));
const post = <T,>(path: string, body: unknown = {}) => call<T>(path, 'POST', body);

export const tasksApi = {
  list: (buyerId: string) => MOCK ? mock(fx.tasks) : call<TaskSummary[]>('?buyer_id=' + encodeURIComponent(buyerId)),
  create: (buyerId: string, text: string) => MOCK ? mock(fx.task) : post<TaskView>('', {buyer_id: buyerId, text}),
  get: (id: string) => MOCK ? mock(fx.task) : call<TaskView>('/' + id),
  settings: (id: string, s: {approval_mode?: ApprovalMode; payment_mode?: PaymentMode}) =>
    MOCK ? mock({...fx.task, settings: {...fx.task.settings, ...s}}) : call<TaskView>('/' + id + '/settings', 'PATCH', s),
  source: (id: string, line: string) => MOCK ? mock(fx.task) : post<TaskView>(`/${id}/lines/${line}/source`),
  negotiation: (id: string, line: string) => MOCK ? mock(fx.negotiation) : call<NegotiationView>(`/${id}/lines/${line}/negotiation`),
  negotiate: (id: string, line: string) => MOCK ? mock(fx.negotiation) : post<NegotiationView>(`/${id}/lines/${line}/negotiate`),
  accept: (id: string, line: string) => MOCK ? mock(fx.negotiation) : post<NegotiationView>(`/${id}/lines/${line}/accept`),
  fillCart: (id: string) => MOCK ? mock(fx.task) : post<TaskView>(`/${id}/cart/fill`, {provider: 'zepto'}),
  setItem: (id: string, item: {product_variant_id: string; store_product_id: string; quantity: number}) =>
    MOCK ? mock(fx.task) : post<TaskView>(`/${id}/cart/items`, item),
  skip: (id: string, line: string, phrase: string) => MOCK ? mock(fx.task) : post<TaskView>(`/${id}/cart/lines/${line}/skip`, {phrase}),
  requestApproval: (id: string) => MOCK ? mock(fx.task) : post<TaskView>(`/${id}/approval`),
  approve: (id: string) => MOCK ? mock({...fx.task, approval: {...fx.task.approval!, status: 'approved' as const}}) : post<TaskView>(`/${id}/approval/approve`),
  reject: (id: string) => MOCK ? mock({...fx.task, approval: {...fx.task.approval!, status: 'rejected' as const}}) : post<TaskView>(`/${id}/approval/reject`),
  execute: (id: string) => MOCK ? mock(fx.task) : post<TaskView>(`/${id}/execute`),
  confirm: (id: string, line: string) => MOCK ? mock(fx.task) : post<TaskView>(`/${id}/lines/${line}/confirm`),
  dispute: (id: string, line: string) => MOCK ? mock(fx.task) : post<TaskView>(`/${id}/lines/${line}/dispute`),
  timeline: (id: string) => MOCK ? mock(fx.timeline) : call<TimelineView>(`/${id}/timeline`),
};

async function plain<T>(path: string, method = 'GET', body?: unknown): Promise<T> {
  const r = await fetch(path, {method, headers: body === undefined ? {} : {'Content-Type': 'application/json'}, body: body === undefined ? undefined : JSON.stringify(body)});
  const data = await r.json().catch(() => ({}));
  if (!r.ok) {
    const d = data?.detail;
    throw new ApiError(d?.code ?? 'error', d?.message ?? (typeof d === 'string' ? d : 'Something went wrong'), r.status);
  }
  return data as T;
}

export const billingApi = {
  credits: () => MOCK ? mock(fx.credits) : plain<Credits>('/api/billing/credits'),
  wallet: () => MOCK ? mock(fx.wallet) : plain<Wallet>('/api/billing/wallet'),
  topup: (amountPaise: number) => MOCK ? mock({url: '#topup-mock'}) : plain<{url: string}>('/api/billing/wallet/topup', 'POST', {amount_paise: amountPaise}),
  checkout: (pack: string) => MOCK ? mock({url: '#buy-credits-mock'}) : plain<{url: string}>('/api/billing/credits/checkout', 'POST', {pack}),
  /** Back from Stripe Checkout: the server asks Stripe for the session and credits it (same path as the webhook). */
  confirm: (sessionId: string) => MOCK ? mock({confirmed: true}) : plain<{confirmed: boolean; pending?: boolean}>('/api/billing/checkout/confirm', 'POST', {session_id: sessionId}),
};

export const watchesApi = {
  list: () => MOCK ? mock(fx.watches) : plain<Watch[]>('/api/watches'),
  create: (w: {phrase: string; provider: Provider; target_price_paise?: number; restock: boolean}) =>
    MOCK ? mock<Watch>({watch_id: 'w' + Date.now(), ...w, status: 'watching', last_checked_at: new Date().toISOString()}) : plain<Watch>('/api/watches', 'POST', w),
  remove: (id: string) => MOCK ? mock({ok: true}) : plain<unknown>('/api/watches/' + encodeURIComponent(id), 'DELETE'),
};

/** Exact rupees with paise, for split amounts (gross = net + fee must visibly add up). */
export const inrExact = (paise: number | null | undefined) => paise == null ? '—'
  : new Intl.NumberFormat('en-IN', {style: 'currency', currency: 'INR', minimumFractionDigits: 2, maximumFractionDigits: 2}).format(paise / 100);
export const inr = (paise: number | null | undefined) => paise == null ? '—'
  : new Intl.NumberFormat('en-IN', {style: 'currency', currency: 'INR', maximumFractionDigits: 0}).format(paise / 100);
