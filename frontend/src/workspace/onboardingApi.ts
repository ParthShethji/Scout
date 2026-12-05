// Typed client for /api/onboarding (marketplace/onboarding_api.py, docs/day5-onboarding.md). ?mock=1 answers from
// onboardingFixtures.ts and keeps edits in memory, so the whole flow can be clicked through without a server.
import {ApiError, MOCK} from './api';
import * as fx from './onboardingFixtures';
import type {
  OnboardingState, StepId, StepState, SuggestionsAnswer, SuggestionsView,
} from './onboardingTypes';

/** A refused save. ``fields`` maps a field path (e.g. "party_budget_paise", "dietary.allergies") to a message. */
export class OnboardingError extends ApiError {
  constructor(message: string, status: number, public fields: Record<string, string> = {}, public form: string | null = null) {
    super(status === 422 ? 'invalid_request' : status === 404 ? 'not_found' : 'error', message, status);
  }
}

interface FieldIssue {loc?: (string | number)[]; msg?: string; type?: string}

const FIELD_HINTS: Record<string, string> = {
  hedera_account_id: 'Enter a Hedera account ID such as 0.0.12345.',
  erc8004_agent_id: 'Enter your agent number, such as 205.',
  zepto_address_ref: "That isn't a saved address reference.",
  instamart_address_ref: "That isn't a saved address reference.",
};

function issueText(path: string, issue: FieldIssue): string {
  const top = path.split('.')[0];
  if (issue.type === 'extra_forbidden') return "Scout doesn't accept this here. Never paste a private key or recovery phrase.";
  if (issue.type === 'missing') return 'This is required.';
  if (FIELD_HINTS[top] && issue.type === 'string_pattern_mismatch') return FIELD_HINTS[top];
  if (issue.type === 'greater_than') return 'Enter an amount above zero.';
  if (issue.type === 'int_type' || issue.type === 'int_parsing') return 'Enter a whole number.';
  if (issue.type === 'string_too_short') return 'This is too short.';
  if (issue.type === 'string_too_long') return 'This is too long.';
  if (issue.type === 'greater_than_equal' || issue.type === 'less_than_equal') return (issue.msg ?? '').replace(/^Input should be/, 'Must be') + '.';
  return (issue.msg ?? 'Check this field.').replace(/^Value error, /, '');
}

/** Turns a FastAPI error body into field messages (422 issue lists) or one form-level message (409 strings). */
export function parseError(status: number, data: unknown): OnboardingError {
  const detail = (data as {detail?: unknown})?.detail;
  if (Array.isArray(detail)) {
    const fields: Record<string, string> = {};
    let form: string | null = null;
    for (const issue of detail as FieldIssue[]) {
      const loc = (issue.loc ?? []).filter(x => x !== 'body');
      const path = loc.join('.');
      const text = issueText(path, issue);
      if (!path) form = form ?? text;
      else {
        fields[path] = fields[path] ?? text;
        const top = String(loc[0]);
        fields[top] = fields[top] ?? text;
      }
    }
    const message = form ?? 'Some answers need another look.';
    return new OnboardingError(message, status, fields, form);
  }
  const message = typeof detail === 'string' ? detail : status >= 500 ? "Scout's server isn't responding. Try again in a moment." : 'Something went wrong.';
  return new OnboardingError(message, status, {}, message);
}

async function call<T>(path: string, method = 'GET', body?: unknown, headers: Record<string, string> = {}): Promise<T> {
  const r = await fetch('/api/onboarding' + path, {
    method, headers: {...(body === undefined ? {} : {'Content-Type': 'application/json'}), ...headers},
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw parseError(r.status, data);
  return data as T;
}

const enc = encodeURIComponent;

// ----- mock -----------------------------------------------------------------------------------------
let mockState: OnboardingState = structuredClone(fx.onboardingState);
const answered = new Set<string>();
const later = <T,>(fn: () => T) => new Promise<T>((res, rej) => setTimeout(() => {
  try { res(structuredClone(fn())); } catch (e) { rej(e); }
}, 200));

function mockStep<S extends StepId>(step: S): StepState {
  return mockState.steps.find(s => s.step === step)!;
}
function derive() {
  const about = mockStep('about_you'), taste = mockStep('taste'), wallet = mockStep('wallet'), guard = mockStep('guardrails');
  const diet = about.status === 'complete' ? (about.data as {dietary: {eggless: boolean; vegetarian: boolean; allergies: string[]}}).dietary : null;
  const t = taste.status === 'complete' ? taste.data as {favourite_flavours: string[]; avoid_items: string[]} : null;
  mockState.hard_constraints = {scope: 'food', source: 'onboarding', allergens: diet?.allergies ?? [], avoid: t?.avoid_items ?? [],
    dietary: (['eggless', 'vegetarian'] as const).filter(k => diet?.[k])};
  mockState.preferences = t?.favourite_flavours[0] ? {flavour: t.favourite_flavours[0]} : {};
  const missing = [wallet, guard].filter(s => s.status !== 'complete').map(s => s.step as string);
  mockState.missing_for_payment = missing;
  mockState.ready_for_payment = missing.length === 0;
}
function mockSave(step: StepId, data: Record<string, unknown>): OnboardingState {
  const now = new Date().toISOString();
  const s = mockStep(step);
  if (step === 'about_you' && !String(data.name ?? '').trim()) throw new OnboardingError('Some answers need another look.', 422, {name: 'This is required.'});
  if (step === 'guardrails') {
    const g = data as {party_budget_paise: number; per_item_cap_paise: number};
    if (!(g.party_budget_paise > 0)) throw new OnboardingError('Some answers need another look.', 422, {party_budget_paise: 'Enter an amount above zero.'});
    if (!(g.per_item_cap_paise > 0)) throw new OnboardingError('Some answers need another look.', 422, {per_item_cap_paise: 'Enter an amount above zero.'});
    if (g.per_item_cap_paise > g.party_budget_paise) throw new OnboardingError('Per-item cap cannot exceed the party budget', 422, {}, 'Per-item cap cannot exceed the party budget');
  }
  if (step === 'wallet') {
    const id = String(data.hedera_account_id ?? '');
    if (Object.keys(data).length !== 1 || !/^\d{1,5}\.\d{1,5}\.\d{1,12}$/.test(id))
      throw new OnboardingError('Some answers need another look.', 422, {hedera_account_id: FIELD_HINTS.hedera_account_id});
    data = {...(fx.onboardingState.steps[3].data as object), hedera_account_id: id, observed_at: now};
    mockState.links = {...mockState.links!, wallet_account: `https://hashscan.io/testnet/account/${id}`};
  }
  if (step === 'identity') {
    const id = String(data.erc8004_agent_id ?? '');
    if (!/^[0-9]{1,78}$/.test(id)) throw new OnboardingError('Some answers need another look.', 422, {erc8004_agent_id: FIELD_HINTS.erc8004_agent_id});
    data = {erc8004_agent_id: id, status: 'verified', verified: true, verified_at: now, observed_at: now,
      agent_registry: 'eip155:296:0x8004A818BFB912233c491871b3d84c89A494BD9e', reasons: [], warnings: []};
  }
  Object.assign(s, {status: 'complete', data, updated_at: now});
  derive();
  return mockState;
}

// ----- client -----------------------------------------------------------------------------------------
export const onboardingApi = {
  /** 404 (OnboardingError code "not_found") when the buyer has no profile yet. */
  state: (buyerId: string) => MOCK ? later(() => mockState) : call<OnboardingState>('/' + enc(buyerId)),
  /** Creates a new buyer profile with a server-chosen ID. */
  create: () => MOCK ? later(() => mockState) : call<OnboardingState>('', 'POST'),
  save: (buyerId: string, step: StepId, data: Record<string, unknown>) =>
    MOCK ? later(() => mockSave(step, data)) : call<OnboardingState>(`/${enc(buyerId)}/steps/${step}`, 'PUT', data),
  skip: (buyerId: string, step: StepId) => MOCK ? later(() => {
    const s = mockStep(step);
    if (s.status === 'complete') throw new OnboardingError('Step is already complete; edit it instead of skipping', 409, {}, 'Step is already complete; edit it instead of skipping');
    Object.assign(s, {status: 'skipped', data: null, updated_at: new Date().toISOString()});
    derive();
    return mockState;
  }) : call<OnboardingState>(`/${enc(buyerId)}/steps/${step}/skip`, 'POST'),
  refreshWallet: (buyerId: string) => MOCK ? later(() => {
    const w = mockStep('wallet');
    if (w.data) (w.data as {observed_at: string}).observed_at = new Date().toISOString();
    return mockState;
  }) : call<OnboardingState>(`/${enc(buyerId)}/wallet/refresh`, 'POST'),
  /** Links the basket account named by its access code. The code is sent once as a bearer header and never stored. */
  linkBasket: (buyerId: string, accessCode: string) => MOCK ? later(() => {
    if (!accessCode.trim()) throw new OnboardingError('A bearer credential is required', 401, {}, 'A bearer credential is required');
    mockState.delivery = structuredClone(fx.linkedDelivery);
    return mockState;
  }) : call<OnboardingState>(`/${enc(buyerId)}/basket-link`, 'PUT', undefined, {Authorization: 'Bearer ' + accessCode.trim()}),
  useSavedAddress: (buyerId: string, providers: ('zepto' | 'instamart')[]) => MOCK ? later(() => {
    if (!mockState.delivery.linked) throw new OnboardingError('Link your basket account before saving delivery', 409, {}, 'Link your basket account before saving delivery');
    mockSave('delivery', {zepto_address_ref: 'addr_mock', instamart_address_ref: null, zepto_connection_id: 'conn-mock', instamart_connection_id: null});
    mockState.delivery.providers.zepto.address_ref_current = true;
    return mockState;
  }) : call<OnboardingState>(`/${enc(buyerId)}/delivery/use-saved`, 'POST', {providers}),
  suggestions: (buyerId: string, taskId: string) => MOCK
    ? later<SuggestionsView>(() => answered.has(taskId) ? {task_id: taskId, answered: true, suggestions: []} : fx.suggestions(taskId))
    : call<SuggestionsView>(`/${enc(buyerId)}/suggestions?task_id=${enc(taskId)}`),
  answerSuggestions: (buyerId: string, taskId: string, ids: string[], save: boolean) => MOCK ? later<SuggestionsAnswer>(() => {
    answered.add(taskId);
    if (save) {
      for (const s of fx.suggestions(taskId).suggestions.filter(x => ids.includes(x.id))) {
        if (s.attribute === 'flavour') {
          const t = mockStep('taste');
          const d = (t.data ?? {favourite_flavours: [], preferred_stores: [], preferred_brands: [], avoid_items: [], price_sensitivity: 'balanced'}) as {favourite_flavours: string[]};
          d.favourite_flavours = [s.value, ...d.favourite_flavours.filter(f => f !== s.value)];
          Object.assign(t, {status: 'complete', data: d});
        } else {
          const a = mockStep('about_you');
          if (a.data) ((a.data as {dietary: Record<string, unknown>}).dietary)[s.value] = true;
        }
      }
      derive();
    }
    return {task_id: taskId, answered: true, saved: save ? ids : [], suggestions: [], state: mockState};
  }) : call<SuggestionsAnswer>(`/${enc(buyerId)}/suggestions`, 'POST', {task_id: taskId, ids, save}),
};

// ----- formatting -----------------------------------------------------------------------------------
export const rupees = (paise: number | null | undefined) => paise == null ? '' : String(Math.round(paise / 100));
export const usdcAmount = (units: number | null | undefined) => units == null ? '—'
  : (units / 1e6).toLocaleString('en-IN', {minimumFractionDigits: 2, maximumFractionDigits: 2}) + ' USDC';
export const splitList = (text: string) => text.split(/[,\n]/).map(s => s.trim()).filter(Boolean);
