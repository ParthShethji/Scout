import {useEffect, useRef, useState} from 'react';
import {Check, CircleCheck, LoaderCircle, Package, ShoppingCart, Store, TriangleAlert} from 'lucide-react';
import {inr, inrExact, tasksApi} from './api';
import {BudgetBar} from './CheckoutRail';
import {navigate, paths} from './router';
import {ReceiptLine, SandboxTag} from './SourceGroups';
import {ModePill, SubHeader} from './TopBar';
import type {Approval, ApprovalComponent, TaskView} from './types';
import {MODE_LABEL, countdown, effectiveExpiry, errorCode, friendlyError, useNow} from './workspaceUtil';

type Phase = 'idle' | 'approving' | 'executing' | 'rejecting' | 'requesting' | 'done';
const FRESH_CODES = new Set(['approval_mismatch', 'approval_expired', 'approval_required']);

const isSeller = (c: ApprovalComponent) => c.payment.kind === 'scout_seller';
const isStore = (c: ApprovalComponent) => c.payment.kind === 'store';
const usd = (cents: number | undefined) => `$${((cents ?? 0) / 100).toFixed(2)}`;
const isLedger = (c: ApprovalComponent) => c.payment.currency === 'inr';
/** Scout's fee in a display string: INR inside the charge (ledger mode) or USD on top (Connect mode). */
const feeText = (cs: ApprovalComponent[]) => cs.length > 0 && cs.every(isLedger)
  ? inrExact(cs.reduce((t, c) => t + (c.payment.fee_inr_paise ?? 0), 0))
  : usd(cs.reduce((t, c) => t + (c.payment.fee_usd_cents ?? 0), 0));

function ComponentRow({c}: {c: ApprovalComponent}) {
  const kind = isSeller(c) ? 'local' : isStore(c) ? 'cart' : 'other';
  return (
    <li className="ws-comp">
      <div className={'ws-comp__icon ws-comp__icon--' + kind} aria-hidden="true">
        {kind === 'local' ? <Store size={20} strokeWidth={1.8}/> : kind === 'cart' ? <ShoppingCart size={20} strokeWidth={1.8}/> : <Package size={20} strokeWidth={1.8}/>}
      </div>
      <div className="ws-comp__body">
        <div className="ws-spread"><strong>{c.title}</strong><strong>{inr(c.total_paise)}</strong></div>
        {c.detail && <span className="ws-small ws-muted">{c.detail}</span>}
        <div className="ws-pay">
          {isLedger(c) ? <>
            <span>Stripe will charge exactly <strong>{inrExact(c.payment.amount_inr_paise)}</strong>, paid to Scout <SandboxTag/></span>
            <span className="ws-pay__fee">{inrExact(c.payment.payee_net_inr_paise)} to {c.payment.payee} (payout pending) · Scout fee {inrExact(c.payment.fee_inr_paise)}</span>
          </> : <>
            <span>Stripe will charge exactly <strong>{inr(c.payment.amount_inr_paise)} ({usd(c.payment.amount_usd_cents)})</strong> to {c.payment.payee} <SandboxTag/></span>
            <span className="ws-pay__fee">Plus Scout's fee: {usd(c.payment.fee_usd_cents)} <SandboxTag/></span>
          </>}
          {isStore(c) && <span className="ws-tiny ws-muted">{isLedger(c) ? 'Sandbox: no real store order is placed.' : 'The store is a sandbox stand-in: no real order is placed.'}</span>}
        </div>
      </div>
    </li>
  );
}

function summary(a: Approval): string {
  const n = a.components.length;
  if (a.components.every(isLedger)) {
    return `Stripe will make ${n === 1 ? 'one charge' : n + ' separate charges'} to Scout in its sandbox, including ${feeText(a.components)} in Scout fees — nothing else. Payouts to sellers and stores are recorded as pending.`;
  }
  return `Stripe will make ${n === 1 ? 'one charge' : n + ' separate charges'} in its sandbox, plus ${feeText(a.components)} in Scout fees — nothing else.`;
}

function Result({task, approval}: {task: TaskView; approval: Approval}) {
  const ref = useRef<HTMLHeadingElement>(null);
  useEffect(() => ref.current?.focus(), []);
  return (
    <div className="ws-result" role="status">
      <div className="ws-result__icon" aria-hidden="true"><CircleCheck size={30}/></div>
      <h2 ref={ref} tabIndex={-1}>Approved — Scout is on it</h2>
      <ul className="ws-result__list">
        {task.receipts.map((r, i) => (
          <li key={'r' + i}><Check size={16} aria-hidden="true"/><ReceiptLine r={r}/></li>
        ))}
        {task.receipts.length === 0 && approval.components.map(c => (
          <li key={c.scope + c.title}><Check size={16} aria-hidden="true"/>
            <span><strong>{inr(c.payment.amount_inr_paise)}{isLedger(c) ? '' : ` (${usd(c.payment.amount_usd_cents)})`}</strong>{isLedger(c) ? ` to Scout · ${c.payment.payee}'s payout pending` : ` to ${c.payment.payee}`} <SandboxTag/>. The Stripe link will show up in the timeline.</span></li>
        ))}
      </ul>
      <div className="ws-dialog__actions">
        <a className="ws-btn ws-btn--primary ws-btn--grow" href={paths.task(task.task_id)}>Back to the task</a>
        <a className="ws-btn" href={paths.timeline(task.task_id)}>See the timeline</a>
      </div>
    </div>
  );
}

export default function ApproveScreen({taskId, task, loading, onTask}: {
  taskId: string; task: TaskView | null; loading: boolean; onTask: (t: TaskView) => void;
}) {
  const now = useNow();
  const [phase, setPhase] = useState<Phase>('idle');
  const [error, setError] = useState<{code: string | null; text: string} | null>(null);
  const [approvedSnapshot, setApprovedSnapshot] = useState<Approval | null>(null);
  const [executeOnly, setExecuteOnly] = useState(false);
  const titleRef = useRef<HTMLHeadingElement>(null);
  useEffect(() => { if (task) titleRef.current?.focus(); }, [!!task]);

  const approval = task?.approval ?? null;
  const shown = approvedSnapshot ?? approval;
  const fail = (e: unknown) => { setError({code: errorCode(e), text: friendlyError(e)}); setPhase('idle'); };

  const runExecute = async (snap: Approval) => {
    setPhase('executing');
    const done = await tasksApi.execute(taskId);
    onTask(done);
    setApprovedSnapshot(snap);
    setPhase('done');
  };
  const approve = async () => {
    if (!approval) return;
    setError(null);
    const snap = approval;
    try {
      if (!executeOnly) {
        setPhase('approving');
        const approved = await tasksApi.approve(taskId);
        onTask(approved);
        setExecuteOnly(true);
      }
      await runExecute(snap);
    } catch (e) {
      fail(e);
      if (FRESH_CODES.has(errorCode(e) ?? '')) { setExecuteOnly(false); tasksApi.get(taskId).then(onTask).catch(() => {}); }
    }
  };
  const reject = async () => {
    setError(null); setPhase('rejecting');
    try { onTask(await tasksApi.reject(taskId)); navigate(paths.task(taskId)); } catch (e) { fail(e); }
  };
  const fresh = async () => {
    setError(null); setPhase('requesting');
    try { onTask(await tasksApi.requestApproval(taskId)); setExecuteOnly(false); setPhase('idle'); } catch (e) { fail(e); }
  };

  const header = <SubHeader taskId={taskId} taskTitle={task?.title ?? null} current="Approve"/>;

  if (!task && !loading) {
    return (
      <div className="ws-focus">{header}
        <div className="ws-focus__body"><section className="ws-dialog ws-dialog__pad ws-stack" aria-labelledby="approve-title">
          <h1 id="approve-title" className="ws-dialog__h1 ws-dialog__h1--sm">Couldn't load this approval</h1>
          <p className="ws-muted">Scout's server didn't answer, or the task no longer exists.</p>
          <div><a className="ws-btn ws-btn--primary" href={paths.task(taskId)}>Back to the task</a></div>
        </section></div>
      </div>
    );
  }
  if (!task || loading) {
    return (
      <div className="ws-focus">{header}
        <div className="ws-focus__body"><section className="ws-dialog" aria-busy="true" aria-label="Loading approval">
          <div className="ws-dialog__pad ws-stack"><span className="ws-skel ws-skel--short"/><span className="ws-skel ws-skel--title"/><span className="ws-skel ws-skel--line"/><div className="ws-skel-card"/><div className="ws-skel-card"/></div>
        </section></div>
      </div>
    );
  }

  if (phase === 'done' && shown) {
    return <div className="ws-focus">{header}<div className="ws-focus__body"><section className="ws-dialog" role="dialog" aria-label="Approval result"><div className="ws-dialog__pad"><Result task={task} approval={shown}/></div></section></div></div>;
  }

  const status = approval?.status;
  const usable = approval && (status === 'pending' || executeOnly || phase !== 'idle' || (status === 'approved' && task.next_actions.includes('execute')));
  if (!approval || !usable) {
    const canRequest = task.next_actions.includes('request_approval');
    const msg = !approval ? 'There is nothing waiting for your approval on this task.'
      : status === 'rejected' ? 'You said not now to this request. Nothing was charged.'
        : status === 'expired' ? 'This approval expired before it was used. Nothing was charged.'
          : status === 'used' || status === 'approved' ? 'This approval has already been used.' : 'This approval is no longer active.';
    return (
      <div className="ws-focus">{header}
        <div className="ws-focus__body"><section className="ws-dialog" role="dialog" aria-labelledby="approve-title">
          <div className="ws-dialog__pad ws-stack">
            <h1 id="approve-title" ref={titleRef} tabIndex={-1} className="ws-dialog__h1 ws-dialog__h1--sm">Nothing to approve right now</h1>
            <p className="ws-muted ws-m0">{msg}</p>
            {error && <p className="ws-note ws-note--refused" role="alert">{error.text}</p>}
            <div className="ws-dialog__actions">
              {canRequest && <button className="ws-btn ws-btn--primary ws-btn--grow" onClick={fresh} disabled={phase !== 'idle'} aria-busy={phase === 'requesting'}>
                {phase === 'requesting' && <LoaderCircle size={16} className="ws-spin" aria-hidden="true"/>}Ask for a fresh approval</button>}
              <a className="ws-btn" href={paths.task(taskId)}>Back to the task</a>
            </div>
          </div>
        </section></div>
      </div>
    );
  }

  const cd = countdown(effectiveExpiry(approval.request_id, approval.expires_at), now);
  const expired = status === 'pending' && cd.expired;
  const busy = phase !== 'idle';
  const budget = task.budget;
  const after = approval.budget_remaining_after_paise ?? budget.remaining_paise - approval.total_paise;
  const chargeTotal = approval.components.filter(isSeller).reduce((n, c) => n + c.total_paise, 0);
  const label = phase === 'approving' ? 'Approving…' : phase === 'executing' ? 'Charging with Stripe…' : executeOnly || status === 'approved' ? 'Charge with Stripe' : `Approve ${inr(approval.total_paise)}`;

  return (
    <div className="ws-focus">{header}
      <div className="ws-focus__body">
        <section className="ws-dialog" role="dialog" aria-labelledby="approve-title" aria-describedby="approve-desc">
          <div className="ws-dialog__pad ws-dialog__top">
            <div className="ws-spread ws-center">
              <span className="ws-eyebrow">ONE APPROVAL · {MODE_LABEL[approval.mode].toUpperCase()}</span>
              <ModePill mode={approval.payment_mode}/>
            </div>
            <h1 id="approve-title" ref={titleRef} tabIndex={-1} className="ws-dialog__h1">Approve {inr(approval.total_paise)} for {task.title}</h1>
            <p id="approve-desc" className="ws-dialog__lede">{summary(approval)}</p>
          </div>

          {approval.escalated && (
            <div className="ws-dialog__x">
              <p className="ws-note ws-note--warn"><TriangleAlert size={16} aria-hidden="true"/>
                <span><strong>Scout stopped to ask you.</strong> {approval.escalation_reason ?? 'This is outside the limits you set.'}</span></p>
            </div>
          )}

          <ul className="ws-dialog__x ws-comps" aria-label="What you are approving">
            {approval.components.map(c => <ComponentRow key={c.scope + c.title} c={c}/>)}
          </ul>

          <div className="ws-dialog__budget">
            <div className="ws-spread ws-small"><span className="ws-muted">Stripe fees to Scout</span>
              <span>{feeText(approval.components)} <SandboxTag/></span></div>
            <div className="ws-spread ws-small"><span className="ws-muted">Budget</span><span>{inr(budget.total_paise)}</span></div>
            <BudgetBar className="ws-budgetbar ws-budgetbar--thin" total={budget.total_paise}
              parts={[{key: 'local', paise: chargeTotal}, {key: 'quick_commerce', paise: approval.total_paise - chargeTotal}]}
              label={`This approval uses ${inr(approval.total_paise)} of ${inr(budget.total_paise)}`}/>
            <div className="ws-spread ws-strong"><span>Left after this</span><span>{inr(after)}</span></div>
          </div>

          <div className="ws-dialog__pad ws-dialog__fine">
            <span>Bound to this exact cart and deal. If either changes, this approval stops working and Scout asks again.</span>
            {status === 'pending' && (
              <span className={expired ? 'ws-refused' : undefined}>
                {expired ? 'Expired · ask Scout for a fresh approval' : <>Expires in <span role="timer" aria-live="off">{cd.text}</span> · single use</>}
              </span>
            )}
          </div>

          {error && (
            <div className="ws-dialog__x ws-dialog__err">
              <p className="ws-note ws-note--refused" role="alert"><TriangleAlert size={16} aria-hidden="true"/><span>{error.text}</span></p>
            </div>
          )}

          <div className="ws-dialog__pad ws-dialog__actions ws-dialog__bottom">
            {expired || FRESH_CODES.has(error?.code ?? '') ? (
              <button className="ws-btn ws-btn--primary ws-btn--lg ws-btn--grow" onClick={fresh} disabled={busy} aria-busy={phase === 'requesting'}>
                {phase === 'requesting' && <LoaderCircle size={16} className="ws-spin" aria-hidden="true"/>}{phase === 'requesting' ? 'Asking…' : 'Review again'}
              </button>
            ) : (
              <button className="ws-btn ws-btn--primary ws-btn--lg ws-btn--grow" onClick={approve} disabled={busy} aria-busy={phase === 'approving' || phase === 'executing'}>
                {(phase === 'approving' || phase === 'executing') && <LoaderCircle size={16} className="ws-spin" aria-hidden="true"/>}{label}
              </button>
            )}
            {status === 'pending' && !executeOnly && (
              <button className="ws-btn ws-btn--lg" onClick={reject} disabled={busy} aria-busy={phase === 'rejecting'}>
                {phase === 'rejecting' && <LoaderCircle size={16} className="ws-spin" aria-hidden="true"/>}Not now
              </button>
            )}
          </div>
        </section>
      </div>
    </div>
  );
}
