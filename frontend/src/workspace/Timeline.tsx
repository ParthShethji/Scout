// Screen 5 · Timeline (#/tasks/:id/timeline). Workstream C.
import React, {useState} from 'react';
import {LoaderCircle} from 'lucide-react';
import {inr, tasksApi} from './api';
import type {LocalLine, TaskView, TimelineEvent, TimelineView} from './types';
import {DetailFrame, DetailProps, ErrorBanner, LoadingCard, Tabs, clock, describeError, usdcShort, useLoad} from './detail-ui';
import './timeline.css';

type Filter = 'all' | 'money' | 'check';
const FILTERS: {value: Filter; label: string}[] = [{value: 'all', label: 'All'}, {value: 'money', label: 'Money'}, {value: 'check', label: 'Checks'}];
const TONE_LABEL: Record<TimelineEvent['tone'], string> = {ok: 'Done', refused: 'Refused', held: 'Held', pending: 'Pending'};

/** The local line whose money is held in escrow and can be released or disputed. */
function heldLine(task: TaskView | null, view: TimelineView | null): LocalLine | null {
  const g = task?.groups.find(x => x.source === 'local');
  const lines = g && g.source === 'local' ? g.lines : [];
  return lines.find(l => l.status === 'held')
    // Fallback: escrow shows money held but the task snapshot lags (e.g. mock data still says "agreed").
    ?? ((view?.money.in_escrow_paise ?? 0) > 0 ? lines.find(l => l.deal_id && (l.status === 'agreed' || l.status === 'held')) ?? null : null);
}

function shortTitle(line: LocalLine): string {
  const t = line.title.split(/[·,]/)[0].trim();
  // "1.5 kg chocolate cake" -> "Cake": last word reads best on a button.
  const last = t.split(/\s+/).pop() ?? t;
  return last.charAt(0).toUpperCase() + last.slice(1);
}

export default function Timeline({taskId, navigate}: DetailProps) {
  const tl = useLoad(() => tasksApi.timeline(taskId), [taskId]);
  const taskLoad = useLoad(() => tasksApi.get(taskId), [taskId]);
  const view = tl.data, task = taskLoad.data;
  const [filter, setFilter] = useState<Filter>('all');
  const [busy, setBusy] = useState<'confirm' | 'dispute' | null>(null);
  const [confirmDispute, setConfirmDispute] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [done, setDone] = useState<string | null>(null);

  const line = heldLine(task, view);
  const events = (view?.events ?? []).filter(e => filter === 'all' || e.category === filter);

  const act = async (kind: 'confirm' | 'dispute') => {
    if (!line || busy) return;
    setBusy(kind); setActionError(null); setDone(null);
    try {
      const t = kind === 'confirm' ? await tasksApi.confirm(taskId, line.line_id) : await tasksApi.dispute(taskId, line.line_id);
      taskLoad.setData(t);
      setConfirmDispute(false);
      setDone(kind === 'confirm' ? 'Release requested. The seller is paid from escrow.' : 'Problem reported. The money stays held in escrow while it is sorted out.');
      void tl.reload(true);
    } catch (e) { setActionError(describeError(e).message); } finally { setBusy(null); }
  };

  return (
    <DetailFrame taskId={taskId} taskTitle={task?.title ?? null} current="Timeline" navigate={navigate}>
      {tl.error && <ErrorBanner message={tl.error} onRetry={() => tl.reload()} />}
      <div className="tl-grid">
        <main className="tl-main" aria-label="Timeline">
          <div className="tl-head">
            <div className="tl-title">
              <h1>Everything Scout did</h1>
              <span className="dt-muted">Each step is stamped on a public log — amounts and fingerprints only, never your address or budget.</span>
            </div>
            <Tabs<Filter> label="Filter events" idBase="tl" value={filter} onChange={setFilter} options={FILTERS} />
          </div>
          <div id="tl-panel" role="tabpanel" aria-labelledby={`tl-tab-${filter}`}>
            {tl.loading && !view ? <LoadingCard lines={6} h={360} /> : !view ? null : events.length === 0 ? (
              <div className="dt-card dt-empty">{view.events.length === 0 ? 'Nothing has happened on this task yet.' : `No ${filter === 'money' ? 'money' : 'check'} events yet.`}</div>
            ) : (
              <ol className="tl-list">
                {events.map(e => (
                  <li key={e.event_id} className="tl-item">
                    <span className={`tl-dot tl-dot-${e.tone}`} aria-hidden="true" />
                    <div className="tl-text">
                      <strong>{e.title}<span className="dt-sr"> — {TONE_LABEL[e.tone]}</span></strong>
                      {e.detail && <span className="dt-muted">{e.detail}</span>}
                    </div>
                    <time className="tl-time" dateTime={e.at}>{clock(e.at)}</time>
                    <span className="tl-links">
                      {e.links.map(l => (
                        <a key={l.url + l.label} className="dt-ext" href={l.url} target="_blank" rel="noopener noreferrer">
                          {l.label} ↗<span className="dt-sr"> for “{e.title}” (opens in a new tab)</span>
                        </a>
                      ))}
                    </span>
                  </li>
                ))}
              </ol>
            )}
          </div>
        </main>

        <aside className="tl-aside" aria-label="Money summary">
          <section className="dt-card" aria-labelledby="tl-money-h">
            <h2 id="tl-money-h">Where the money is</h2>
            {!view ? (tl.loading ? <LoadingCard lines={3} h={100} /> : <p className="dt-small dt-muted">Not available right now.</p>) : (
              <>
                <div className="dt-row tl-row"><span>In escrow</span><strong>{inr(view.money.in_escrow_paise)}</strong></div>
                <div className="dt-row tl-row"><span>Paid to sellers</span><span>{inr(view.money.paid_out_paise)}</span></div>
                <div className="dt-row tl-row"><span>Refunded</span><span>{inr(view.money.refunded_paise)}</span></div>
                <div className="dt-row tl-row"><span>Quote fees</span><span>{usdcShort(view.money.quote_fees_usdc_units)}</span></div>
              </>
            )}
            {done && <p className="dt-ok" role="status">{done}</p>}
            {actionError && <ErrorBanner message={actionError} onDismiss={() => setActionError(null)} />}
            {line && line.status !== 'disputed' && (
              <div className="tl-actions">
                <span className="dt-small dt-muted">{line.title}{line.seller ? ` · ${line.seller.name}` : ''}</span>
                <button type="button" className="dt-btn dt-btn-primary" onClick={() => act('confirm')} disabled={!!busy} aria-busy={busy === 'confirm'}>
                  {busy === 'confirm' && <LoaderCircle size={16} className="dt-spin" aria-hidden="true" />}{shortTitle(line)} arrived — release
                </button>
                {!confirmDispute ? (
                  <button type="button" className="dt-btn dt-btn-danger" onClick={() => setConfirmDispute(true)} disabled={!!busy}>Something's wrong</button>
                ) : (
                  <div className="tl-confirm" role="group" aria-labelledby="tl-dispute-q">
                    <p id="tl-dispute-q">Report a problem with this order? The {inr(line.agreed_paise)} stays held in escrow — the seller isn't paid until it's resolved.</p>
                    <div className="tl-confirm-actions">
                      <button type="button" className="dt-btn dt-btn-danger" onClick={() => act('dispute')} disabled={!!busy} aria-busy={busy === 'dispute'} autoFocus>
                        {busy === 'dispute' && <LoaderCircle size={16} className="dt-spin" aria-hidden="true" />}Yes, report a problem</button>
                      <button type="button" className="dt-btn dt-btn-ghost" onClick={() => setConfirmDispute(false)} disabled={!!busy}>Cancel</button>
                    </div>
                  </div>
                )}
              </div>
            )}
            {line?.status === 'disputed' && <p className="dt-notice" role="status">You reported a problem. The money stays held in escrow.</p>}
          </section>
          <section className="dt-card" aria-labelledby="tl-log-h">
            <h2 id="tl-log-h" className="tl-h-sm">Public log</h2>
            {view?.topic ? (
              <a className="dt-ext tl-topic" href={view.topic.url} target="_blank" rel="noopener noreferrer">
                Topic {view.topic.id} ↗<span className="dt-sr"> (opens in a new tab)</span></a>
            ) : <span className="dt-small dt-muted">{view ? 'Not posted to the public log yet.' : tl.loading ? 'Loading…' : 'Not available right now.'}</span>}
            <span className="dt-small dt-muted">Anyone can check these steps happened in this order.</span>
          </section>
        </aside>
      </div>
    </DetailFrame>
  );
}
