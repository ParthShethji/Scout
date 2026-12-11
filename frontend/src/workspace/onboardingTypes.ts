// Onboarding contract (marketplace/onboarding.py state_view; docs/day5-onboarding.md).
// Money: integer paise.
import type {ApprovalMode, PaymentMode} from './types';

// The flow is about -> taste -> stores (delivery) -> guardrails -> payment.
export type StepId = 'about_you' | 'taste' | 'delivery' | 'guardrails' | 'payment';
export type StepStatus = 'pending' | 'complete' | 'skipped';
export const STEP_IDS: StepId[] = ['about_you', 'taste', 'delivery', 'guardrails', 'payment'];

export interface AboutYou {
  name: string; city: string; household_size: number;
  dietary: {vegetarian: boolean; eggless: boolean; allergies: string[]};
}
export type PriceSensitivity = 'value' | 'balanced' | 'premium';
export interface Taste {
  favourite_flavours: string[]; preferred_stores: string[]; preferred_brands: string[]; avoid_items: string[];
  price_sensitivity: PriceSensitivity;
}
export interface Delivery {
  zepto_address_ref: string | null; instamart_address_ref: string | null;
  zepto_connection_id: string | null; instamart_connection_id: string | null;
}
export interface Guardrails {
  party_budget_paise: number; per_item_cap_paise: number; approval_mode: ApprovalMode; payment_mode: PaymentMode;
  /** Spending caps in integer paise (both required); the per-order cap never exceeds the monthly cap. */
  per_order_cap_paise: number; monthly_cap_paise: number;
  /** Optional: Scout asks you before any purchase above auto_approve_under_paise, and before new merchants. */
  auto_approve_under_paise?: number; ask_new_merchants?: boolean; blocked_categories?: string[];
  per_merchant_cap_paise?: number;
}
/** Stripe saves the card; Scout keeps only that one was saved. */
export interface PaymentData {method_saved: true}
export interface StepData {
  about_you: AboutYou; taste: Taste; delivery: Delivery; guardrails: Guardrails; payment: PaymentData;
}

export interface StepState<S extends StepId = StepId> {
  step: S; status: StepStatus; required_before_payment: boolean; skippable: boolean;
  data: StepData[S] | null; updated_at: string | null;
}

export interface ProviderDelivery { state: string; connected: boolean; address_selected: boolean; address_ref_current: boolean }
export interface DeliveryStatus {
  state: 'not_linked' | 'linked'; linked: boolean; linked_at?: string | null;
  providers: {zepto: ProviderDelivery; instamart: ProviderDelivery};
}

export interface OnboardingState {
  buyer_id: string;
  /** Flow order as named by the server. */
  flow: string[];
  /** Flow steps not yet answered. Guardrails stay listed until saved. */
  missing: string[];
  /** Stores whose connection expired. Only these resurface; onboarding is never re-run. */
  reconnect: ('zepto' | 'instamart' | 'shopify')[];
  payment: {customer: boolean; status: StepStatus; method_saved: boolean; skippable: boolean; updated_at: string | null};
  steps: StepState[];
  delivery: DeliveryStatus;
  ready_for_payment: boolean;
  missing_for_payment: string[];
  hard_constraints: {scope: 'food'; dietary: string[]; allergens: string[]; avoid: string[]; source: 'onboarding'};
  weights: Record<string, number>;
  preferences: Record<string, string>;
}

export interface Suggestion {
  id: string; attribute: 'flavour' | 'dietary' | string; value: string; evidence: string[]; title: string; message: string;
}
export interface SuggestionsView { task_id: string; answered: boolean; suggestions: Suggestion[] }
export interface SuggestionsAnswer extends SuggestionsView { saved: string[]; state: OnboardingState }

/** Typed accessor: the saved data of a completed step (null when pending or skipped). */
export function stepData<S extends StepId>(state: OnboardingState | null | undefined, step: S): StepData[S] | null {
  const s = state?.steps.find(x => x.step === step);
  return s && s.status === 'complete' ? (s.data as StepData[S] | null) : null;
}
export function stepStatus(state: OnboardingState | null | undefined, step: StepId): StepStatus {
  return state?.steps.find(x => x.step === step)?.status ?? 'pending';
}
/** Setup is finished when every step is answered (saved or skipped) and Scout can pay. */
export function setupDone(state: OnboardingState): boolean {
  return state.steps.every(s => s.status !== 'pending') && state.ready_for_payment;
}
