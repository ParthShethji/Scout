import {useEffect, useRef, useState} from 'react';
import {ArrowLeft, Search, SlidersHorizontal} from 'lucide-react';
import CreditsChip from './CreditsChip';
import WalletChip from './WalletChip';
import NewTask from './NewTask';
import {paths} from './router';
import type {PaymentMode} from './types';

export function Brand() {
  return (
    <a className="ws-brand" href={paths.home()} aria-label="Scout home">
      <span className="ws-brand__mark" aria-hidden="true"><Search size={18} strokeWidth={2.2}/></span>Scout
    </a>
  );
}

export function ModePill({mode}: {mode: PaymentMode | null}) {
  if (!mode) return null;
  return (
    <span className={'ws-pill ws-pill--' + mode}>
      <span className="ws-pill__dot" aria-hidden="true"/>{mode === 'real' ? 'Real payments' : 'Test mode'}
    </span>
  );
}

function Account({buyer}: {buyer: string}) {
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const close = (e: MouseEvent | KeyboardEvent) => {
      if (e instanceof KeyboardEvent ? e.key === 'Escape' : !ref.current?.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener('mousedown', close); document.addEventListener('keydown', close);
    return () => { document.removeEventListener('mousedown', close); document.removeEventListener('keydown', close); };
  }, [open]);
  return (
    <div className="ws-account" ref={ref}>
      <button className="ws-account__btn" aria-label="Account" aria-expanded={open} aria-controls="ws-account-menu" onClick={() => setOpen(o => !o)}>
        {(buyer[0] || 'S').toUpperCase()}
      </button>
      {open && (
        <div id="ws-account-menu" className="ws-account__menu">
          <div className="ws-account__who">Signed in as <strong>{buyer}</strong></div>
          <a href={paths.onboarding()}>Profile &amp; guardrails</a>
          <a href="?view=basket">Open the basket view</a>
          <a href="?view=legacy">Open the classic marketplace</a>
        </div>
      )}
    </div>
  );
}

/** Opens onboarding for edits. A dot shows while setup still has unanswered steps. */
function ProfileLink({incomplete}: {incomplete: boolean}) {
  return (
    <a className="ob-profilelink" href={paths.onboarding()} aria-label={incomplete ? 'Profile & guardrails (setup not finished)' : 'Profile & guardrails'}>
      <SlidersHorizontal size={18} aria-hidden="true"/>
      {incomplete && <span className="ob-profilelink__dot" aria-hidden="true"/>}
      <span className="ob-profilelink__label">Profile &amp; guardrails</span>
    </a>
  );
}

export function TopBar({buyer, paymentMode, onCreate, creating, setupIncomplete = false}: {
  buyer: string; paymentMode: PaymentMode | null; onCreate: (text: string) => Promise<boolean>; creating: boolean; setupIncomplete?: boolean;
}) {
  return (
    <header className="ws-topbar">
      <Brand/>
      <NewTask onCreate={onCreate} busy={creating}/>
      <ProfileLink incomplete={setupIncomplete}/>
      <WalletChip/>
      <CreditsChip/>
      <ModePill mode={paymentMode}/>
      <Account buyer={buyer}/>
    </header>
  );
}

/** Breadcrumb header used by the focused screens (approve, and C's screens). */
export function SubHeader({taskId, taskTitle, current}: {taskId: string; taskTitle: string | null; current: string}) {
  return (
    <header className="ws-subheader">
      <nav aria-label="Breadcrumb" className="ws-subheader__crumbs">
        <a href={paths.task(taskId)}><ArrowLeft size={15} aria-hidden="true"/>{taskTitle ?? 'Back to task'}</a>
        <span aria-hidden="true">/</span>
        <span aria-current="page" className="ws-subheader__current">{current}</span>
      </nav>
    </header>
  );
}
