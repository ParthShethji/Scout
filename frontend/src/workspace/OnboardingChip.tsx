// Small onboarding pieces used inside the workspace: the "From your profile" chip and the first-run banner.
import {useState} from 'react';
import {ArrowRight, Sparkles, UserRound, X} from 'lucide-react';
import {inr} from './api';
import './onboarding.css';
import {setupDone, stepData, type OnboardingState} from './onboardingTypes';
import {paths} from './router';
import type {ApprovalMode} from './types';

export const MODE_PHRASE: Record<ApprovalMode, string> = {
  approve_each: 'approve each step', approve_final: 'approve final cart', trusted_within_limits: 'trusted within limits',
};

/** What the planner and checkout will take from the profile, in the order a person reads it. */
export function profileParts(state: OnboardingState): string[] {
  const parts: string[] = [...state.hard_constraints.dietary];
  if (state.hard_constraints.allergens.length) parts.push('no ' + state.hard_constraints.allergens.join(', no '));
  const flavour = stepData(state, 'taste')?.favourite_flavours[0];
  if (flavour) parts.push(flavour + ' cake');
  const g = stepData(state, 'guardrails');
  if (g) parts.push('budget ' + inr(g.party_budget_paise), MODE_PHRASE[g.approval_mode]);
  return parts;
}

/** "From your profile: eggless · budget ₹6,000 · approve final cart" — onboarding answers the planner uses. */
export function ProfileChip({state, compact}: {state: OnboardingState | null; compact?: boolean}) {
  if (!state) return null;
  const parts = profileParts(state);
  if (parts.length === 0) return null;
  return (
    <a className={'ob-chip' + (compact ? ' ob-chip--compact' : '')} href={paths.onboarding('summary')}
      title="Scout adds these to every request. Select to edit your profile.">
      <Sparkles size={14} aria-hidden="true"/>
      <span><span className="ob-chip__lead">From your profile:</span> {parts.join(' · ')}</span>
      <span className="ws-sr"> (edit profile)</span>
    </a>
  );
}

const DISMISS_KEY = 'scout.setup_banner_dismissed';

function remaining(state: OnboardingState | null): {done: number; text: string} {
  if (!state) return {done: 0, text: 'Tell Scout a little about you so it can plan the way you like.'};
  const done = state.steps.filter(s => s.status !== 'pending').length;
  const pay = state.missing_for_payment.some(m => m.startsWith('wallet')) || state.missing_for_payment.includes('guardrails');
  return {done, text: pay
    ? 'Add your agent wallet and spending limits before Scout can pay for a cake. Everything else is optional.'
    : 'A few optional steps are left. You can finish them now or any time later.'};
}

/** First-run nudge. Never blocks: tasks still work, and it can be dismissed for this session. */
export function SetupBanner({state, missing}: {state: OnboardingState | null; missing: boolean}) {
  const [hidden, setHidden] = useState(() => { try { return sessionStorage.getItem(DISMISS_KEY) === '1'; } catch { return false; } });
  if (hidden || (!missing && (!state || setupDone(state)))) return null;
  const {done, text} = remaining(missing ? null : state);
  return (
    <div className="ob-banner-wrap">
      <section className="ob-banner" aria-labelledby="ob-banner-h">
        <span className="ob-banner__icon" aria-hidden="true"><UserRound size={20}/></span>
        <div className="ob-banner__body">
          <h2 id="ob-banner-h">{missing ? 'Set up Scout in a few minutes' : `Finish setting up Scout · ${done} of 6 done`}</h2>
          <p>{text}</p>
        </div>
        <a className="ws-btn ws-btn--primary" href={paths.onboarding()}>{missing ? 'Get started' : 'Finish setup'} <ArrowRight size={16} aria-hidden="true"/></a>
        <button className="ws-iconbtn" aria-label="Hide for now" onClick={() => {
          setHidden(true); try { sessionStorage.setItem(DISMISS_KEY, '1'); } catch { /* private mode */ }
        }}><X size={16} aria-hidden="true"/></button>
      </section>
    </div>
  );
}
