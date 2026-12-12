// Tiny hash router for the task workspace (routes in docs/day4-task-api.md).
import {useEffect, useState} from 'react';
import {STEP_IDS, type StepId} from './onboardingTypes';

export type Route =
  | {name: 'home'}
  | {name: 'task'; taskId: string}
  | {name: 'approve'; taskId: string}
  | {name: 'negotiation'; taskId: string; lineId: string}
  | {name: 'cart'; taskId: string}
  | {name: 'timeline'; taskId: string}
  | {name: 'onboarding'; step: StepId | 'summary' | null}
  | {name: 'business'}
  | {name: 'not_found'};

const seg = (s: string) => decodeURIComponent(s);

export function parseHash(hash: string): Route {
  const parts = hash.replace(/^#\/?/, '').split('?')[0].split('/').filter(Boolean);
  if (parts.length === 0) return {name: 'home'};
  if (parts[0] === 'wallet' && parts.length === 1) return {name: 'home'}; // Stripe's return URL: #/wallet?topup=success
  if (parts[0] === 'business') return parts.length === 1 ? {name: 'business'} : {name: 'not_found'};
  if (parts[0] === 'onboarding') {
    if (parts.length === 1) return {name: 'onboarding', step: null};
    const step = seg(parts[1]);
    if (parts.length === 2 && (step === 'summary' || (STEP_IDS as string[]).includes(step))) return {name: 'onboarding', step: step as StepId | 'summary'};
    return {name: 'not_found'};
  }
  if (parts[0] !== 'tasks' || !parts[1]) return {name: 'not_found'};
  const taskId = seg(parts[1]);
  const rest = parts.slice(2);
  if (rest.length === 0) return {name: 'task', taskId};
  if (rest.length === 1 && rest[0] === 'approve') return {name: 'approve', taskId};
  if (rest.length === 1 && rest[0] === 'cart') return {name: 'cart', taskId};
  if (rest.length === 1 && rest[0] === 'timeline') return {name: 'timeline', taskId};
  if (rest.length === 3 && rest[0] === 'lines' && rest[2] === 'negotiation') return {name: 'negotiation', taskId, lineId: seg(rest[1])};
  return {name: 'not_found'};
}

const enc = encodeURIComponent;
export const paths = {
  home: () => '#/',
  task: (id: string) => `#/tasks/${enc(id)}`,
  approve: (id: string) => `#/tasks/${enc(id)}/approve`,
  negotiation: (id: string, line: string) => `#/tasks/${enc(id)}/lines/${enc(line)}/negotiation`,
  cart: (id: string) => `#/tasks/${enc(id)}/cart`,
  timeline: (id: string) => `#/tasks/${enc(id)}/timeline`,
  business: () => '#/business',
  onboarding: (step?: StepId | 'summary') => step ? `#/onboarding/${step}` : '#/onboarding',
};

export function navigate(hash: string, opts: {replace?: boolean} = {}) {
  if (opts.replace) {
    history.replaceState(history.state, '', location.pathname + location.search + hash);
    window.dispatchEvent(new HashChangeEvent('hashchange'));
  } else {
    location.hash = hash;
  }
}

export function useRoute(): Route {
  const [route, setRoute] = useState<Route>(() => parseHash(location.hash));
  useEffect(() => {
    const onChange = () => setRoute(parseHash(location.hash));
    window.addEventListener('hashchange', onChange);
    return () => window.removeEventListener('hashchange', onChange);
  }, []);
  return route;
}
