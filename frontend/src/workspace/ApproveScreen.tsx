import {useEffect, useRef, useState} from 'react';
import {Check, CircleCheck, LoaderCircle, Package, ShoppingCart, Store, TriangleAlert} from 'lucide-react';
import {inr, tasksApi, usdc} from './api';
import {BudgetBar} from './CheckoutRail';
import {navigate, paths} from './router';
import {ModePill, SubHeader} from './TopBar';
import type {Approval, ApprovalComponent, TaskView} from './types';
import {MODE_LABEL, countdown, effectiveExpiry, errorCode, friendlyError, useNow} from './workspaceUtil';

type Phase = 'idle' | 'approving' | 'executing' | 'rejecting' | 'requesting' | 'done';
const FRESH_CODES = new Set(['approval_mismatch', 'approval_expired', 'approval_required']);

const isEscrow = (c: ApprovalComponent) => c.usdc_units != null;
const isCart = (c: ApprovalComponent) => c.scope === 'zepto_cart';

function ComponentRow({c}: {c: ApprovalComponent}) {
  const kind = isEscrow(c) ? 'local' : isCart(c) ? 'cart' : 'other';
  return (
    <li className="ws-comp">
      <div className={'ws-comp__icon ws-comp__icon--' + kind} aria-hidden="true">
        {kind === 'local' ? <Store size={20} strokeWidth={1.8}/> : kind === 'cart' ? <ShoppingCart size={20} strokeWidth={1.8}/> : <Package size={20} strokeWidth={1.8}/>}
      </div>
      <div className="ws-comp__body">
        <div className="ws-spread"><strong>{c.title}</strong><strong>{inr(c.total_paise)}</strong></div>
        {c.detail && <span className="ws-small ws-muted">{c.detail}</span>}
        {isEscrow(c) && <span className="ws-tiny ws-muted">Held in escrow as {usdc(c.usdc_units)} · released when you confirm delivery</span>}
        {isCart(c) && <span className="ws-tiny ws-muted">Delivery fees as Zepto shows them at checkout</span>}
      </div>
    </li>
  );
}

function summary(a: Approval): string {
  const escrow = a.components.filter(isEscrow).length;
  const parts: string[] = [];
  if (escrow) parts.push(escrow === 1 ? "hold the seller's money in escrow" : "hold the sellers' money in escrow");
  if (a.components.some(isCart)) parts.push(a.payment_mode === 'real' ? 'place the Zepto order' : 'prepare a test Zepto order (nothing is placed)');
  const other = a.components.filter(c => !isEscrow(c) && !isCart(c)).length;
  if (other) parts.push(`go ahead with ${other === 1 ? 'one more item' : other + ' more items'}`);
  return parts.length ? `Scout will ${parts.join(' and ')} — nothing else.` : 'Scout will act only on what is listed here — nothing else.';
}

function Result({task, approval}: {task: TaskView; approval: Approval}) {
  const escrow = approval.components.filter(isEscrow);
  const ref = useRef<HTMLHeadingElement>(null);
  useEffect(() => ref.current?.focus(), []);
  return (
    <div className="ws-result" role="status">
      <div className="ws-result__icon" aria-hidden="true"><CircleCheck size={30}/></div>
      <h2 ref={ref} tabIndex={-1}>Approved — Scout is on it</h2>
      <ul className="ws-result__list">
        {escrow.map(c => (
          <li key={c.scope + c.title}><Check size={16} aria-hidden="true"/><span><strong>{inr(c.total_paise)} held in escrow</strong> for {c.title} · {usdc(c.usdc_units)}. Released when you confirm delivery.</span></li>
        ))}
        {task.receipts.map((r, i) => (
          <li key={'r' + i}><Check size={16} aria-hidden="true"/><span><strong>Zepto {r.order_placed ? 'order placed' : 'receipt — dry run'}</strong> · {inr(r.subtotal_paise)}. {r.notice}</span></li>
        ))}
        {task.receipts.length === 0 && approval.components.some(isCart) && (
          <li><Check size={16} aria-hidden="true"/><span><strong>Zepto receipt</strong> — {approval.payment_mode === 'test' ? 'dry run, order not placed' : 'on its way'}. It will show up in the timeline.</span></li>
        )}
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
  const escrowTotal = approval.components.filter(isEscrow).reduce((n, c) => n + c.total_paise, 0);
  const real = approval.payment_mode === 'real';
  const label = phase === 'approving' ? 'Approving…' : phase === 'executing' ? (real ? 'Holding money & placing order…' : 'Holding money & preparing dry run…') : executeOnly || status === 'approved' ? (real ? 'Hold money & place order' : 'Hold money & run dry run') : `Approve ${inr(approval.total_paise)}`;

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
            <div className="ws-spread ws-small"><span className="ws-muted">Budget</span><span>{inr(budget.total_paise)}</span></div>
            <BudgetBar className="ws-budgetbar ws-budgetbar--thin" total={budget.total_paise}
              parts={[{key: 'local', paise: escrowTotal}, {key: 'quick_commerce', paise: approval.total_paise - escrowTotal}]}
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
