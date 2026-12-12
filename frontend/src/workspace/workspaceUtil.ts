// Small helpers for the workspace and approve screens (workstream B).
import {useEffect, useState} from 'react';
import {ApiError, MOCK} from './api';
import type {ApprovalMode, LocalStatus, Source, Stage} from './types';

/** Buyer identity for the task list: ?buyer=…, else the last one used, else the demo buyer. */
export function buyerId(): string {
  const fromUrl = new URLSearchParams(location.search).get('buyer');
  try {
    if (fromUrl) { localStorage.setItem('scout.buyer_id', fromUrl); return fromUrl; }
    return localStorage.getItem('scout.buyer_id') || 'buyer-onboarding-demo';
  } catch { return fromUrl || 'buyer-onboarding-demo'; }
}

export function useNow(intervalMs = 1000): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => { const t = setInterval(() => setNow(Date.now()), intervalMs); return () => clearInterval(t); }, [intervalMs]);
  return now;
}

/** Fixtures are pinned to a fixed date; in mock mode measure times relative to the newest fixture time instead. */
export function relativeTime(iso: string, now: number): string {
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return '';
  const diff = Math.max(0, now - t) / 1000;
  if (diff < 60) return 'just now';
  const min = Math.round(diff / 60);
  if (min < 60) return `${min} min`;
  const h = Math.round(min / 60);
  if (h < 24) return `${h} h`;
  const d = Math.round(h / 24);
  if (d < 7) return `${d} d`;
  return new Date(t).toLocaleDateString('en-IN', {day: 'numeric', month: 'short'});
}

/** In mock mode, pretend "now" is a few minutes after the fixture's task started so copy reads like the design. */
export const mockNow = (createdAt: string) => Date.parse(createdAt) + 10 * 60_000;

export function countdown(expiresAt: string, now: number): {text: string; expired: boolean; seconds: number} {
  const seconds = Math.max(0, Math.floor((Date.parse(expiresAt) - now) / 1000));
  const m = Math.floor(seconds / 60), s = seconds % 60;
  const text = m >= 60 ? `${Math.floor(m / 60)} h ${m % 60} min` : `${m}:${String(s).padStart(2, '0')}`;
  return {text, expired: seconds <= 0, seconds};
}

/** In mock mode the fixture expiry is in the past; give it a stable 9:42 from first render. */
const mockExpiry = new Map<string, string>();
export function effectiveExpiry(requestId: string, expiresAt: string): string {
  if (!MOCK) return expiresAt;
  if (!mockExpiry.has(requestId)) mockExpiry.set(requestId, new Date(Date.now() + 582_000).toISOString());
  return mockExpiry.get(requestId)!;
}

const MESSAGES: Record<string, string> = {
  approval_required: 'This needs your approval first. Ask Scout for a fresh approval.',
  approval_mismatch: 'The cart or deal changed — review again.',
  approval_expired: 'This approval expired. Ask Scout for a fresh one.',
  approval_consumed: 'This approval was already used. Nothing was charged twice.',
  real_mode_not_enabled: "Real payments aren't turned on for this task.",
  real_mode_forbidden_in_ci: 'Real payments are blocked in this environment.',
  real_mode_payment_method_not_chosen: 'Choose a payment method before turning on real payments.',
  zepto_session_expired: 'Your Zepto session expired. Reconnect Zepto and try again.',
  delivery_address_required: 'Add a delivery address before Scout places an order.',
  not_found: "We couldn't find that task. It may have been removed.",
  payment_failed: "The payment didn't go through, so nothing was charged. Approve again to retry.",
  over_budget: 'This would go over your budget, so nothing was paid. Remove something or raise the budget.',
  over_item_cap: 'This is above your per-item limit, so nothing was paid. Raise the limit in Profile & guardrails if you want it.',
};

export function errorCode(e: unknown): string | null { return e instanceof ApiError ? e.code : null; }

export function friendlyError(e: unknown): string {
  if (e instanceof ApiError) {
    if (MESSAGES[e.code]) return MESSAGES[e.code];
    // invalid_state and other refusals carry fixed server text that says what is wrong: show it as is.
    if (e.code === 'invalid_state' && e.message) return e.message;
    if (e.code === 'error' && e.status >= 500) return "Scout's server isn't responding. Try again in a moment.";
    return e.message;
  }
  if (e instanceof TypeError) return "Can't reach Scout right now. Check your connection and try again.";
  return (e as Error)?.message || 'Something went wrong.';
}

export const STEPS: {stage: Stage; label: string}[] = [
  {stage: 'plan', label: 'Plan'}, {stage: 'source', label: 'Source'}, {stage: 'approve', label: 'Approve'},
  {stage: 'pay', label: 'Pay'}, {stage: 'deliver', label: 'Deliver'},
];
export const stageIndex = (stage: Stage) => stage === 'done' ? STEPS.length : STEPS.findIndex(s => s.stage === stage);

export const MODE_LABEL: Record<ApprovalMode, string> = {
  approve_each: 'Each step', approve_final: 'Final cart', trusted_within_limits: 'Within limits',
};
export const MODE_HINT: Record<ApprovalMode, string> = {
  approve_each: 'Scout asks before every payment, deal and cart.',
  approve_final: 'Scout does the legwork and asks once, for the final cart.',
  trusted_within_limits: 'Scout goes ahead inside your budget and asks only when something looks off.',
};

export const SOURCE_LABEL: Record<Source, string> = {local: 'Local sellers', quick_commerce: 'Quick commerce', ecommerce: 'E-commerce'};

export const LOCAL_STATUS: Record<LocalStatus, {label: string; tone: 'ok' | 'held' | 'refused' | 'neutral'}> = {
  planned: {label: 'Not started', tone: 'neutral'},
  sourcing: {label: 'Finding sellers', tone: 'held'},
  negotiating: {label: 'Negotiating', tone: 'held'},
  agreed: {label: 'Agreed', tone: 'ok'},
  held: {label: 'Charged via Stripe (sandbox)', tone: 'held'},
  released: {label: 'Paid', tone: 'ok'},
  refunded: {label: 'Refunded', tone: 'neutral'},
  disputed: {label: 'Disputed', tone: 'refused'},
};

export function missLabel(reason: string): string {
  return ({no_match: 'No match yet', over_budget: 'Over line budget', out_of_stock: 'Out of stock', quantity_limit: 'Quantity limit'} as Record<string, string>)[reason]
    ?? reason.replaceAll('_', ' ');
}

export const cap = (s: string) => s ? s[0].toUpperCase() + s.slice(1) : s;
