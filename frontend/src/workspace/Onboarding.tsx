// Onboarding flow at #/onboarding and #/onboarding/<step> (build plan section 1-0): six skippable, editable
// steps, then a summary. Wallet and guardrails are required before Scout can pay for a cake.
import {useEffect, useRef, useState} from 'react';
import {ArrowLeft, ArrowRight, Check, CircleAlert, LoaderCircle, Lock, ShieldCheck} from 'lucide-react';
import {inr} from './api';
import {OnboardingError, onboardingApi, usdcAmount} from './onboardingApi';
import {MODE_PHRASE, ProfileChip} from './OnboardingChip';
import {STEP_COMPONENTS, STEP_META} from './OnboardingSteps';
import {STEP_IDS, setupDone, stepData, stepStatus, type OnboardingState, type StepId} from './onboardingTypes';
import {navigate, paths} from './router';
import {Brand} from './TopBar';
import {cap} from './workspaceUtil';
import './onboarding.css';

function Header() {
  return (
    <header className="ws-topbar ob-top">
      <Brand/>
      <span className="ob-top__title">Profile &amp; guardrails</span>
      <a className="ws-link ob-top__back" href={paths.home()}><ArrowLeft size={15} aria-hidden="true"/>Back to your tasks</a>
    </header>
  );
}

function Stepper({state, current}: {state: OnboardingState; current: StepId | 'summary'}) {
  const done = state.steps.filter(s => s.status !== 'pending').length;
  return (
    <nav className="ob-stepper" aria-label="Setup steps">
      <div className="ob-progress">
        <span className="ws-small ws-muted">{done} of 6 answered</span>
        <span className="ob-progress__bar" role="progressbar" aria-valuemin={0} aria-valuemax={6} aria-valuenow={done} aria-label="Setup progress">
          <span style={{width: done / 6 * 100 + '%'}}/>
        </span>
      </div>
      <ol className="ob-steps">
        {STEP_IDS.map((id, i) => {
          const status = stepStatus(state, id);
          const active = id === current;
          return (
            <li key={id}>
              <a href={paths.onboarding(id)} className={'ob-step' + (active ? ' ob-step--active' : '') + ' ob-step--' + status} aria-current={active ? 'step' : undefined}>
                <span className="ob-step__num" aria-hidden="true">{status === 'complete' ? <Check size={13} strokeWidth={3}/> : i + 1}</span>
                <span className="ob-step__text">
                  <span className="ob-step__name">{STEP_META[id].short}</span>
                  <span className="ob-step__status">
                    {status === 'complete' ? (id === 'wallet' && stepData(state, 'wallet')?.status === 'verified' ? 'Connected' : 'Saved') : status === 'skipped' ? 'Skipped' : 'To do'}
                    {(id === 'wallet' || id === 'guardrails') && status !== 'complete' && ' · needed to pay'}
                  </span>
                </span>
              </a>
            </li>
          );
        })}
        <li>
          <a href={paths.onboarding('summary')} className={'ob-step ob-step--summary' + (current === 'summary' ? ' ob-step--active' : '')} aria-current={current === 'summary' ? 'step' : undefined}>
            <span className="ob-step__num" aria-hidden="true"><ShieldCheck size={13}/></span>
            <span className="ob-step__text"><span className="ob-step__name">Summary</span></span>
          </a>
        </li>
      </ol>
    </nav>
  );
}

function summaryLine(state: OnboardingState, id: StepId): string {
  switch (id) {
    case 'about_you': {
      const d = stepData(state, 'about_you');
      if (!d) break;
      const rules = [...state.hard_constraints.dietary, ...d.dietary.allergies.map(a => 'no ' + a)];
      return `${d.name} · ${d.city} · ${d.household_size} at home${rules.length ? ' · ' + rules.join(', ') : ''}`;
    }
    case 'taste': {
      const d = stepData(state, 'taste');
      if (!d) break;
      return [d.favourite_flavours.length ? 'Likes ' + d.favourite_flavours.join(', ') : 'No favourite flavours',
        d.avoid_items.length ? 'never ' + d.avoid_items.join(', ') : '', cap(d.price_sensitivity) + ' prices'].filter(Boolean).join(' · ');
    }
    case 'delivery': {
      const p = state.delivery.providers;
      if (!state.delivery.linked) break;
      const saved = (['Zepto', 'Instamart'] as const).filter((_, i) => [p.zepto, p.instamart][i].address_ref_current);
      return saved.length ? saved.join(' and ') + ' address saved' : 'Basket linked · no address chosen yet';
    }
    case 'wallet': {
      const d = stepData(state, 'wallet');
      if (!d) break;
      return d.status === 'verified' ? `${d.hedera_account_id} · allowance ${usdcAmount(d.usdc_allowance_units)}` : `${d.hedera_account_id} · ${d.status.replace('_', ' ')}`;
    }
    case 'guardrails': {
      const d = stepData(state, 'guardrails');
      if (!d) break;
      return `${inr(d.party_budget_paise)} per party · ${inr(d.per_item_cap_paise)} per item · ${MODE_PHRASE[d.approval_mode]} · ${d.payment_mode === 'test' ? 'test mode' : 'real payments'}`;
    }
    case 'identity': {
      const d = stepData(state, 'identity');
      if (!d) break;
      return `Agent #${d.erc8004_agent_id} · ${d.verified ? 'verified' : d.status === 'rejected' ? 'not accepted' : 'not verified yet'}`;
    }
  }
  return stepStatus(state, id) === 'skipped' ? 'Skipped for now' : 'Not answered yet';
}

function Summary({state}: {state: OnboardingState}) {
  const h = useRef<HTMLHeadingElement>(null);
  useEffect(() => { h.current?.focus(); }, []);
  const done = setupDone(state);
  return (
    <section className="ob-card" aria-labelledby="ob-sum-h">
      <div className="ob-card__head">
        <div className="ws-eyebrow">SUMMARY</div>
        <h1 id="ob-sum-h" ref={h} tabIndex={-1} className="ob-card__title">{done ? "You're all set" : state.ready_for_payment ? 'Ready when you are' : 'Almost there'}</h1>
        <p className="ob-lede">Scout uses these answers on every task. You can change any of them later from <strong>Profile &amp; guardrails</strong>.</p>
      </div>
      <div className="ob-card__body">
        <ul className="ob-summary">
          {STEP_IDS.map(id => {
            const status = stepStatus(state, id);
            return (
              <li key={id} className="ob-summary__row">
                <span className={'ob-summary__dot ob-summary__dot--' + status} aria-hidden="true">{status === 'complete' && <Check size={12} strokeWidth={3}/>}</span>
                <div className="ws-stack-2 ob-grow">
                  <strong>{STEP_META[id].title}{(id === 'wallet' || id === 'guardrails') && <span className="ws-tiny ws-muted"> · required before paying</span>}</strong>
                  <span className="ws-small ws-muted">{summaryLine(state, id)}</span>
                </div>
                <a className="ws-link" href={paths.onboarding(id)}>Edit<span className="ws-sr"> {STEP_META[id].title}</span></a>
              </li>
            );
          })}
        </ul>
        {state.ready_for_payment
          ? <p className="ws-note ob-note--ok"><ShieldCheck size={16} aria-hidden="true"/>Scout can pay for approved cake orders from your wallet, within your guardrails.</p>
          : <p className="ws-note ws-note--warn"><Lock size={16} aria-hidden="true"/>You can start a task now. Scout will plan and compare, but it can't pay for a cake until your wallet and guardrails are done.</p>}
        <div className="ob-preview">
          <span className="ws-tiny ws-muted">What Scout will add to your next request</span>
          <ProfileChip state={state}/>
        </div>
      </div>
      <div className="ob-card__foot">
        <a className="ws-btn" href={paths.onboarding(STEP_IDS[STEP_IDS.length - 1])}>Back</a>
        <a className="ws-btn ws-btn--primary ws-btn--lg" href={paths.home()}>Start your first task <ArrowRight size={16} aria-hidden="true"/></a>
      </div>
    </section>
  );
}

function Welcome({onStart, busy, error}: {onStart: () => void; busy: boolean; error: string | null}) {
  return (
    <section className="ob-card ob-card--welcome" aria-labelledby="ob-welcome-h">
      <div className="ob-card__head">
        <div className="ws-eyebrow">WELCOME</div>
        <h1 id="ob-welcome-h" className="ob-card__title">Let's set up Scout</h1>
        <p className="ob-lede">Six short steps: about you, your taste, delivery, your agent wallet, guardrails and your agent's ID. Skip anything and come back to it later. Only the wallet and guardrails are needed before Scout can pay.</p>
      </div>
      {error && <p className="ws-note ws-note--refused ob-formerr" role="alert"><CircleAlert size={16} aria-hidden="true"/>{error}</p>}
      <div className="ob-card__foot">
        <a className="ws-btn" href={paths.home()}>Not now</a>
        <button className="ws-btn ws-btn--primary ws-btn--lg" onClick={onStart} disabled={busy} aria-busy={busy}>
          {busy && <LoaderCircle size={16} className="ws-spin" aria-hidden="true"/>}Get started
        </button>
      </div>
    </section>
  );
}

export default function Onboarding({buyer, state, missing, failed, step, onState, onCreated, onRetry}: {
  buyer: string; state: OnboardingState | null; missing: boolean; failed: boolean; step: StepId | 'summary' | null;
  onState: (s: OnboardingState) => void; onCreated: (s: OnboardingState) => void; onRetry: () => void;
}) {
  const [creating, setCreating] = useState(false);
  const [createErr, setCreateErr] = useState<string | null>(null);

  // "#/onboarding" opens the first unanswered step, or the summary when everything is answered.
  useEffect(() => {
    if (step !== null || !state) return;
    const next = state.steps.find(s => s.status === 'pending')?.step;
    navigate(paths.onboarding(next ?? 'summary'), {replace: true});
  }, [step, state]);

  // Move focus to the step heading on step change so keyboard and screen-reader users land on it.
  useEffect(() => {
    if (step && step !== 'summary') document.getElementById('ob-step-h')?.focus();
  }, [step]);

  const create = async () => {
    setCreating(true); setCreateErr(null);
    try { onCreated(await onboardingApi.create()); }
    catch (e) { setCreateErr(e instanceof OnboardingError ? e.message : "Can't reach Scout right now. Try again in a moment."); }
    finally { setCreating(false); }
  };

  let body: React.ReactNode;
  if (missing) body = <Welcome onStart={create} busy={creating} error={createErr}/>;
  else if (failed && !state) body = (
    <section className="ob-card" aria-labelledby="ob-fail-h">
      <div className="ob-card__head">
        <h1 id="ob-fail-h" className="ob-card__title">Couldn't load your profile</h1>
        <p className="ob-lede">Scout's server didn't answer. Your answers are safe; try again in a moment.</p>
      </div>
      <div className="ob-card__foot"><span/><button className="ws-btn ws-btn--primary" onClick={onRetry}>Try again</button></div>
    </section>
  );
  else if (!state || step === null) body = (
    <section className="ob-card" aria-busy="true" aria-label="Loading your profile">
      <div className="ob-card__head"><span className="ws-skel ws-skel--short"/><span className="ws-skel ws-skel--title"/><span className="ws-skel ws-skel--line"/></div>
    </section>
  );
  else if (step === 'summary') body = <Summary state={state}/>;
  else {
    const index = STEP_IDS.indexOf(step);
    const Step = STEP_COMPONENTS[step];
    const goto = (i: number) => navigate(i >= STEP_IDS.length ? paths.onboarding('summary') : paths.onboarding(STEP_IDS[i]));
    body = <Step key={step + buyer} buyer={buyer} state={state} onState={onState} index={index}
      onNext={() => goto(index + 1)} onBack={index > 0 ? () => goto(index - 1) : null}/>;
  }

  return (
    <div className="ob">
      <Header/>
      <div className="ob-layout">
        {state && step !== null && !missing && <Stepper state={state} current={step}/>}
        <main className="ob-main" id="ws-main">{body}</main>
      </div>
    </div>
  );
}
