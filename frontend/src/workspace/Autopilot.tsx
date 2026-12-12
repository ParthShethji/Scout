import {useState} from 'react';
import {Bot, CheckCircle2, CircleAlert, LoaderCircle} from 'lucide-react';
import {inr, tasksApi} from './api';
import {paths} from './router';
import type {TaskView} from './types';
import {friendlyError} from './workspaceUtil';

const STEP_TEXT: Record<string, string> = {
  source: 'Asking sellers for quotes', negotiate: 'Agents are negotiating the price', fill: 'Filling your store carts',
  approve: 'Checking your limits', pay: 'Paying with Stripe (sandbox)',
};
const STOP_TEXT: Record<string, string> = {
  out_of_credits: 'Your agent ran out of credits. Buy credits and start the task again.',
  over_limits: 'This would go over your limits, so nothing was paid.',
  payment_failed: "The payment didn't go through, so nothing was charged.",
  insufficient_wallet_balance: 'Your Scout wallet is short. Add money and start the task again.',
  restart: 'Scout restarted while working on this. Start the task again.',
  error: 'Something went wrong, so Scout stopped. Nothing was charged.',
};
const SKIP_TEXT: Record<string, string> = {
  no_seller_within_limits: 'no seller agreed to a price within your limits',
  no_quotes: 'no seller quoted in time',
};

/** The hands-free run: progress while agents work, one approval card when needed, then what was bought. */
export default function AutopilotCard({task, onTask}: {task: TaskView; onTask: (t: TaskView) => void}) {
  const run = task.autopilot!;
  const [busy, setBusy] = useState<'approve' | 'reject' | null>(null);
  const [error, setError] = useState<string | null>(null);
  const local = task.lines.filter(l => l.tier === 'local');

  const decide = async (approve: boolean) => {
    setBusy(approve ? 'approve' : 'reject'); setError(null);
    try { onTask(await (approve ? tasksApi.approve(task.task_id) : tasksApi.reject(task.task_id))); }
    catch (e) { setError(friendlyError(e)); } finally { setBusy(null); }
  };

  return (
    <section className="ws-card ap-card" aria-live="polite">
      {run.status === 'running' && (
        <div className="ap-row"><LoaderCircle className="ap-spin" size={20} aria-hidden="true"/>
          <div><h2>Your agent is on it</h2>
            <p className="ws-muted">{STEP_TEXT[run.step?.step ?? ''] ?? 'Planning your task'}…</p></div></div>
      )}

      {run.status === 'awaiting_approval' && task.approval && (
        <div>
          <div className="ap-row"><Bot size={20} aria-hidden="true"/><h2>Approve {inr(task.approval.total_paise)}?</h2></div>
          <ul className="ap-list">
            {task.approval.components.map(c => <li key={c.scope}><span>{c.title}</span><b>{inr(c.total_paise)}</b></li>)}
          </ul>
          <p className="ws-muted">This is over what you let Scout pay on its own. One tap and it pays (Stripe sandbox).</p>
          <div className="ap-actions">
            <button className="ws-btn ws-btn--primary" disabled={!!busy} onClick={() => decide(true)}>
              {busy === 'approve' ? 'Paying…' : 'Approve and pay'}</button>
            <button className="ws-btn" disabled={!!busy} onClick={() => decide(false)}>Not now</button>
          </div>
        </div>
      )}

      {run.status === 'done' && task.summary && (
        <div>
          <div className="ap-row"><CheckCircle2 size={20} aria-hidden="true"/>
            <h2>{task.summary.bought.length ? "Done. Here's what I bought" : 'Done. Nothing needed buying'}</h2></div>
          <ul className="ap-list">
            {task.summary.bought.map((b, i) => <li key={i}><span>{b.title}{b.kind === 'deal' ? ` from ${b.merchant}` : ''}</span><b>{inr(b.amount_paise)}</b></li>)}
            {task.summary.skipped.map((s, i) => <li key={'s' + i} className="ap-skip"><span>Skipped: {s.title}</span><span>{SKIP_TEXT[s.reason] ?? s.reason}</span></li>)}
          </ul>
          {task.summary.bought.length > 0 && <p className="ap-total">Total {inr(task.summary.total_paise)} · Charged by Stripe (sandbox)</p>}
        </div>
      )}

      {run.status === 'stopped' && (
        <div className="ap-row"><CircleAlert size={20} aria-hidden="true"/>
          <div><h2>Scout stopped</h2><p className="ws-muted">{STOP_TEXT[run.reason ?? 'error'] ?? STOP_TEXT.error}</p></div></div>
      )}

      {error && <p className="ws-error" role="alert">{error}</p>}
      {local.length > 0 && (
        <p className="ap-links">{local.map(l => <a key={l.line_id} href={paths.negotiation(task.task_id, l.line_id)}>Read the agent conversation for {l.title}</a>)}</p>
      )}
    </section>
  );
}
