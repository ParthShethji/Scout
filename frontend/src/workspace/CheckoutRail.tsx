import {useRef} from 'react';
import {ArrowRight, Check, TriangleAlert} from 'lucide-react';
import {inr} from './api';
import {paths} from './router';
import {Busy} from './SourceGroups';
import type {ApprovalMode, PaymentMode, Source, TaskView} from './types';
import {MODE_HINT, MODE_LABEL, SOURCE_LABEL, countdown, effectiveExpiry, useNow} from './workspaceUtil';

export interface RailActions {
  setApprovalMode: (m: ApprovalMode) => void;
  setPaymentMode: (m: PaymentMode) => void;
  requestApproval: () => void;
  execute: () => void;
}

const SOURCES: Source[] = ['local', 'quick_commerce', 'ecommerce'];
const MODES: ApprovalMode[] = ['approve_each', 'approve_final', 'trusted_within_limits'];

export function BudgetBar({total, parts, className = 'ws-budgetbar', label}: {
  total: number; parts: {key: string; paise: number}[]; className?: string; label: string;
}) {
  return (
    <div className={className} role="img" aria-label={label}>
      {parts.filter(p => p.paise > 0).map(p => (
        <span key={p.key} className={'ws-seg ws-seg--' + p.key} style={{width: Math.min(100, total > 0 ? p.paise / total * 100 : 0) + '%'}}/>
      ))}
    </div>
  );
}

function Budget({task}: {task: TaskView}) {
  const {budget} = task;
  const present = new Set(task.groups.filter(g => g.source !== 'ecommerce' || g.lines.length > 0).map(g => g.source));
  const rows = SOURCES.filter(s => present.has(s) || (budget.by_source[s] ?? 0) > 0);
  return (
    <section className="ws-card ws-rail__card" aria-labelledby="ws-budget-h">
      <div className="ws-spread ws-baseline"><h2 id="ws-budget-h">Budget</h2><span className="ws-small ws-muted">{inr(budget.total_paise)} · private</span></div>
      <BudgetBar total={budget.total_paise} parts={rows.map(s => ({key: s, paise: budget.by_source[s] ?? 0}))}
        label={`${inr(budget.committed_paise)} of ${inr(budget.total_paise)} committed`}/>
      <dl className="ws-rows">
        {rows.map(s => (
          <div key={s} className="ws-spread"><dt><span className={'ws-key ws-seg--' + s} aria-hidden="true"/>{SOURCE_LABEL[s]}</dt><dd>{inr(budget.by_source[s] ?? 0)}</dd></div>
        ))}
        <div className="ws-spread ws-rows__total"><dt>Left</dt><dd>{inr(budget.remaining_paise)}</dd></div>
      </dl>
    </section>
  );
}

function ApprovalModeControl({value, onChange, disabled}: {value: ApprovalMode; onChange: (m: ApprovalMode) => void; disabled: boolean}) {
  const refs = useRef<(HTMLButtonElement | null)[]>([]);
  const onKey = (e: React.KeyboardEvent, i: number) => {
    const step = e.key === 'ArrowRight' || e.key === 'ArrowDown' ? 1 : e.key === 'ArrowLeft' || e.key === 'ArrowUp' ? -1 : 0;
    if (!step || disabled) return;
    e.preventDefault();
    const next = (i + step + MODES.length) % MODES.length;
    refs.current[next]?.focus();
    onChange(MODES[next]);
  };
  return (
    <div role="radiogroup" aria-labelledby="ws-asks-h" aria-describedby="ws-asks-hint" className="ws-segmented" aria-disabled={disabled || undefined}>
      {MODES.map((m, i) => (
        <button key={m} ref={el => { refs.current[i] = el; }} role="radio" aria-checked={value === m} tabIndex={value === m ? 0 : -1}
          aria-disabled={disabled || undefined} onClick={() => !disabled && value !== m && onChange(m)} onKeyDown={e => onKey(e, i)}>
          {MODE_LABEL[m]}
        </button>
      ))}
    </div>
  );
}

function RealSwitch({task, onChange, disabled}: {task: TaskView; onChange: (m: PaymentMode) => void; disabled: boolean}) {
  const {settings} = task;
  const on = settings.payment_mode === 'real';
  const dialog = useRef<HTMLDialogElement>(null);
  const unavailable = !on && !settings.real_available;
  const hint = on ? 'On — approved orders are paid with real money'
    : unavailable ? `Unavailable — ${settings.real_unavailable_reason ?? 'not set up yet'}`
      : 'Off — orders stop at a dry-run receipt';
  return (
    <div className="ws-spread ws-center">
      <div className="ws-stack-2">
        <span className="ws-strong" id="ws-real-label">Real payments</span>
        <span className="ws-tiny ws-muted" id="ws-real-hint">{hint}</span>
      </div>
      <button role="switch" aria-checked={on} aria-labelledby="ws-real-label" aria-describedby="ws-real-hint"
        className="ws-switch" disabled={unavailable} aria-disabled={disabled || undefined}
        onClick={() => { if (!disabled) on ? onChange('test') : dialog.current?.showModal(); }}>
        <span className="ws-switch__knob" aria-hidden="true"/>
      </button>
      <dialog ref={dialog} className="ws-confirm" aria-labelledby="ws-real-dlg-h" aria-describedby="ws-real-dlg-p">
        <form method="dialog" className="ws-stack">
          <div className="ws-confirm__icon" aria-hidden="true"><TriangleAlert size={22}/></div>
          <h2 id="ws-real-dlg-h">Turn on real payments?</h2>
          <p id="ws-real-dlg-p">After your next approval, Scout will hold real money in escrow and place real orders for this task. Test receipts stop.</p>
          <div className="ws-confirm__actions">
            <button value="cancel" className="ws-btn" autoFocus>Keep test mode</button>
            <button value="ok" className="ws-btn ws-btn--danger" onClick={() => onChange('real')}>Turn on real payments</button>
          </div>
        </form>
      </dialog>
    </div>
  );
}

function ApprovalCard({task, busy, actions}: {task: TaskView; busy: string | null; actions: RailActions}) {
  const now = useNow();
  const a = task.approval;
  const next = task.next_actions;
  if (a && a.status === 'pending') {
    const cd = countdown(effectiveExpiry(a.request_id, a.expires_at), now);
    return (
      <section className="ws-card ws-rail__card ws-ready" aria-labelledby="ws-ready-h">
        <div className="ws-spread ws-center">
          <h2 id="ws-ready-h">{a.escalated ? 'Scout needs you' : 'Ready to approve'}</h2>
          <span className={'ws-small ' + (cd.expired ? 'ws-refused' : 'ws-held-ink')}>{cd.expired ? 'expired' : 'expires ' + cd.text}</span>
        </div>
        {a.escalated && a.escalation_reason && <p className="ws-note ws-note--warn">{a.escalation_reason}</p>}
        <dl className="ws-rows">
          {a.components.map(c => (
            <div key={c.scope + c.title} className="ws-spread"><dt>{c.title}{c.scope === 'cake_deal' ? ' · escrow hold' : ''}</dt><dd>{inr(c.total_paise)}</dd></div>
          ))}
          <div className="ws-spread ws-rows__total ws-rows__total--lg"><dt>Total</dt><dd>{inr(a.total_paise)}</dd></div>
        </dl>
        <a className="ws-btn ws-btn--primary ws-btn--block" href={paths.approve(task.task_id)}>Review &amp; approve</a>
        <span className="ws-tiny ws-muted ws-lh">
          One approval covers {a.components.length === 2 ? 'both' : a.components.length > 2 ? 'all of them' : 'it'}. If the cart or deal changes, Scout asks again.
        </span>
      </section>
    );
  }
  if (a && a.status === 'approved' && next.includes('execute')) {
    return (
      <section className="ws-card ws-rail__card ws-ready" aria-labelledby="ws-ready-h">
        <h2 id="ws-ready-h">Approved</h2>
        <p className="ws-small ws-muted ws-lh">You approved {inr(a.total_paise)}. Scout is ready to hold the money and place the order.</p>
        <button className="ws-btn ws-btn--primary ws-btn--block" disabled={!!busy} aria-busy={busy === 'execute'} onClick={actions.execute}>
          <Busy on={busy === 'execute'}/>{busy === 'execute' ? 'Working…' : 'Hold money & place order'}
        </button>
      </section>
    );
  }
  if (next.includes('request_approval')) {
    return (
      <section className="ws-card ws-rail__card ws-ready" aria-labelledby="ws-ready-h">
        <h2 id="ws-ready-h">Ready for your approval</h2>
        <p className="ws-small ws-muted ws-lh">
          {a && (a.status === 'expired' || a.status === 'rejected') ? `The last request was ${a.status}. ` : ''}
          Scout will gather everything that's ready into one request for you to approve.
        </p>
        <button className="ws-btn ws-btn--primary ws-btn--block" disabled={!!busy} aria-busy={busy === 'request'} onClick={actions.requestApproval}>
          <Busy on={busy === 'request'}/>{busy === 'request' ? 'Preparing…' : 'Request approval'}
        </button>
      </section>
    );
  }
  if (task.receipts.length > 0 || (a && a.status === 'used')) {
    return (
      <section className="ws-card ws-rail__card" aria-labelledby="ws-ready-h">
        <h2 id="ws-ready-h"><Check size={16} aria-hidden="true" className="ws-ok"/> Approved and placed</h2>
        {task.receipts.map((r, i) => (
          <div key={i} className="ws-receipt">
            <div className="ws-spread"><span className="ws-strong">{r.provider === 'zepto' ? 'Zepto' : r.provider} · {r.order_placed ? 'order placed' : 'dry run'}</span><span>{inr(r.subtotal_paise)}</span></div>
            <span className="ws-tiny ws-muted">{r.notice}</span>
          </div>
        ))}
        <a className="ws-link" href={paths.timeline(task.task_id)}>See every step <ArrowRight size={14} aria-hidden="true"/></a>
      </section>
    );
  }
  return (
    <section className="ws-card ws-rail__card ws-rail__card--quiet" aria-labelledby="ws-ready-h">
      <h2 id="ws-ready-h">Nothing to approve yet</h2>
      <p className="ws-small ws-muted ws-lh">When a deal is agreed or the cart is filled, Scout puts it here for one approval.</p>
    </section>
  );
}

export default function CheckoutRail({task, busy, actions, profileMode = null}: {
  task: TaskView; busy: string | null; actions: RailActions;
  /** The buyer's default approval mode from onboarding (Profile & guardrails), when set. */
  profileMode?: ApprovalMode | null;
}) {
  const mode = task.settings.approval_mode;
  return (
    <aside aria-label="Checkout" className="ws-rail">
      <Budget task={task}/>
      <section className="ws-card ws-rail__card" aria-labelledby="ws-asks-h">
        <h2 id="ws-asks-h">How Scout asks you</h2>
        <ApprovalModeControl value={mode} disabled={busy === 'settings'} onChange={actions.setApprovalMode}/>
        <p id="ws-asks-hint" className="ws-tiny ws-muted ws-lh ws-m0">{MODE_HINT[mode]}</p>
        {profileMode && (
          <a className="ws-tiny ob-railnote" href={paths.onboarding('guardrails')}>
            {profileMode === mode ? 'Your default from Profile & guardrails' : `Your profile default is “${MODE_LABEL[profileMode]}”`}
          </a>
        )}
        <RealSwitch task={task} onChange={actions.setPaymentMode} disabled={busy === 'settings'}/>
      </section>
      <ApprovalCard task={task} busy={busy} actions={actions}/>
    </aside>
  );
}
