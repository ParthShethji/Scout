// Screen 2 · Negotiation with a local seller (#/tasks/:id/lines/:line/negotiation). Workstream C.
import React, {useEffect, useState} from 'react';
import {Ban, Check, LoaderCircle, ShieldCheck} from 'lucide-react';
import {inr, tasksApi, usdc} from './api';
import type {LocalLine, LocalStatus, Message, NegotiationView, OfferStep, SellerChecked, TaskView} from './types';
import {DetailFrame, DetailProps, ErrorBanner, LoadingCard, Skeleton, clock, describeError, usdcShort, useLoad} from './detail-ui';
import './negotiation.css';

const STATUS_LABEL: Record<LocalStatus, string> = {
  planned: 'Planned', sourcing: 'Getting quotes', negotiating: 'Negotiating', agreed: 'Agreed', held: 'Paid into escrow',
  released: 'Paid out', refunded: 'Refunded', disputed: 'Disputed',
};

function localLines(task: TaskView | null): LocalLine[] {
  const g = task?.groups.find(x => x.source === 'local');
  return g && g.source === 'local' ? g.lines : [];
}

export default function Negotiation({taskId, lineId, navigate}: DetailProps) {
  const taskLoad = useLoad(() => tasksApi.get(taskId), [taskId]);
  const task = taskLoad.data;
  const line = localLines(task).find(l => l.line_id === lineId) ?? (lineId ? null : localLines(task)[0] ?? null);
  const resolvedLine = lineId ?? line?.line_id ?? null;

  const neg = useLoad<NegotiationView | null>(
    () => resolvedLine ? tasksApi.negotiation(taskId, resolvedLine) : Promise.resolve(null), [taskId, resolvedLine]);
  const view = neg.data;
  const [busy, setBusy] = useState<'negotiate' | 'accept' | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);

  // Poll every 3 s while the agents are still talking.
  useEffect(() => {
    if (view?.status !== 'negotiating') return;
    const t = setInterval(() => { void neg.reload(true); }, 3000);
    return () => clearInterval(t);
  }, [view?.status, neg.reload]);

  const act = async (kind: 'negotiate' | 'accept') => {
    if (!resolvedLine || busy) return;
    setBusy(kind); setActionError(null);
    try {
      const v = kind === 'negotiate' ? await tasksApi.negotiate(taskId, resolvedLine) : await tasksApi.accept(taskId, resolvedLine);
      neg.setData(v);
      if (kind === 'accept') void taskLoad.reload(true);
    } catch (e) { setActionError(describeError(e).message); } finally { setBusy(null); }
  };

  const crumb = 'Negotiation · local seller';
  const loading = (taskLoad.loading && !task) || (neg.loading && !view && !!resolvedLine);
  const loadError = neg.error ?? taskLoad.error;

  return (
    <DetailFrame taskId={taskId} taskTitle={task?.title ?? null} current={crumb} navigate={navigate} wide>
      {loadError && <ErrorBanner message={loadError} onRetry={() => { void taskLoad.reload(); void neg.reload(); }} />}
      {actionError && <ErrorBanner message={actionError} onDismiss={() => setActionError(null)} />}
      {loading ? <NegotiationSkeleton /> : !view ? (
        !loadError && <div className="dt-card dt-empty">No local seller line to negotiate for this task yet.</div>
      ) : (
        <div className="ng-grid">
          <SellersPanel view={view} line={line} />
          <main className="ng-main" aria-label="Negotiation">
            <Summary view={view} />
            <OfferLadder offers={view.offers} />
            <Conversation messages={view.messages} sellerName={view.sellers.find(s => s.status === 'chosen')?.name ?? line?.seller?.name ?? 'Seller'} />
          </main>
          <aside className="ng-deal" aria-label="Deal">
            <section className="dt-card dt-card-strong">
              <h2 className="ng-h-lg">Deal terms</h2>
              <div className="dt-row"><span>Price</span><span>{inr(view.agreed_paise ?? lastOffer(view.offers)?.price_paise)}</span></div>
              <div className="dt-row"><span>Paid as</span><span>{view.usdc_units == null ? '—' : `${usdc(view.usdc_units).replace(' USDC', '')} ${task?.settings.payment_mode === 'real' ? '' : 'testnet '}USDC`}</span></div>
              <div className="dt-row"><span>How</span><span>Held in escrow until delivery</span></div>
              <div className="dt-row"><span>If it goes wrong</span><span>Dispute keeps money held</span></div>
              {(view.can_negotiate || view.can_accept) && (
                <div className="ng-actions">
                  {view.can_accept && (
                    <button type="button" className="dt-btn dt-btn-primary" onClick={() => act('accept')} disabled={!!busy} aria-busy={busy === 'accept'}>
                      {busy === 'accept' ? <><LoaderCircle size={16} className="dt-spin" aria-hidden="true" />Accepting…</> : <><Check size={16} aria-hidden="true" />Accept</>}
                    </button>
                  )}
                  {view.can_negotiate && (
                    <button type="button" className="dt-btn" onClick={() => act('negotiate')} disabled={!!busy} aria-busy={busy === 'negotiate'}>
                      {busy === 'negotiate' ? <><LoaderCircle size={16} className="dt-spin" aria-hidden="true" />Negotiating…</> : 'Negotiate one round'}
                    </button>
                  )}
                </div>
              )}
              {view.status === 'negotiating' && <p className="dt-small dt-muted ng-live" role="status">Agents are talking — this updates every few seconds.</p>}
              {view.deal_id || view.agreed_paise != null ? (
                <a href={`#/tasks/${encodeURIComponent(taskId)}`} className="dt-btn dt-btn-primary ng-approve"
                  onClick={e => { e.preventDefault(); navigate(`#/tasks/${encodeURIComponent(taskId)}`); }}>Add to approval</a>
              ) : (
                <p className="dt-small dt-muted">You can add this to your approval once a price is agreed.</p>
              )}
            </section>
            <section className="dt-card">
              <h2 className="ng-h-sm">What stays private</h2>
              <p className="ng-private">Your budget and cap never reach the seller. The seller's lowest price never reaches you. The public log only sees amounts and hashes.</p>
            </section>
          </aside>
        </div>
      )}
    </DetailFrame>
  );
}

function lastOffer(offers: OfferStep[]): OfferStep | undefined { return offers[offers.length - 1]; }

function SellersPanel({view, line}: {view: NegotiationView; line: LocalLine | null}) {
  return (
    <aside className="ng-sellers" aria-label="Sellers">
      <h2>Sellers checked</h2>
      {view.sellers.length === 0 && <p className="dt-small dt-muted">No sellers checked yet.</p>}
      {view.sellers.map(s => <SellerCard key={(s.agent_id ?? '') + s.name} s={s} status={view.status} line={line} />)}
      <p className="ng-fee-note">
        Each quote costs a small fee ({view.quote_fee_usdc_units != null ? usdcShort(view.quote_fee_usdc_units) : '0.01 USDC'}), paid by your agent only when a quote is actually issued.
      </p>
    </aside>
  );
}

function SellerCard({s, status, line}: {s: SellerChecked; status: LocalStatus; line: LocalLine | null}) {
  const seller = line?.seller && line.seller.name === s.name ? line.seller : null;
  const chosen = s.status === 'chosen';
  const verifiedCheck = s.checks.find(c => /^verified/i.test(c));
  const otherChecks = s.checks.filter(c => c !== verifiedCheck);
  const verified = seller?.verified ?? !!verifiedCheck;
  return (
    <article className={'ng-seller' + (chosen ? ' ng-seller-chosen' : '')} aria-label={s.name}>
      <div className="ng-seller-head">
        <strong>{s.name}</strong>
        {chosen ? <span className="dt-badge">{STATUS_LABEL[status]}</span>
          : s.status === 'rejected' ? <span className="dt-badge dt-badge-refused">Rejected</span>
          : <span className="dt-badge dt-badge-neutral">Considered</span>}
      </div>
      {verified && (
        <div className="ng-verified"><ShieldCheck size={15} aria-hidden="true" />
          {verifiedCheck ?? (s.agent_id ? `Verified agent #${s.agent_id} on Hedera` : 'Verified agent on Hedera')}
        </div>
      )}
      {otherChecks.length > 0 && (
        <ul className="ng-checks" aria-label="Checks passed">
          {otherChecks.map(c => <li key={c}>{c}<span aria-hidden="true"> ✓</span></li>)}
        </ul>
      )}
      {s.status === 'rejected' && (
        <p className="ng-reason">{s.reason ?? 'Did not pass checks'} — Scout won't pay or share details with it.</p>
      )}
      {s.status === 'considered' && s.reason && <p className="ng-reason">{s.reason}</p>}
      {seller?.registration_url && (
        <a className="dt-ext" href={seller.registration_url} target="_blank" rel="noopener noreferrer">
          Registration ↗<span className="dt-sr"> (opens in a new tab)</span>
        </a>
      )}
    </article>
  );
}

function Summary({view}: {view: NegotiationView}) {
  const current = view.agreed_paise ?? lastOffer(view.offers)?.price_paise ?? null;
  return (
    <section className="dt-card ng-summary">
      <div className="ng-summary-title">
        <h1>{view.title}</h1>
        <span className="dt-muted">{view.detail}</span>
      </div>
      <dl className="ng-figures">
        <div><dt>First quote</dt><dd className="ng-fig ng-struck">{view.first_quote_paise == null ? '—' : <s><span className="dt-sr">was </span>{inr(view.first_quote_paise)}</s>}</dd></div>
        <div><dt>{view.agreed_paise != null ? 'Agreed' : 'Latest offer'}</dt><dd className="ng-fig ng-agreed">{inr(current)}</dd></div>
        <div><dt>Saved</dt><dd className="ng-fig">{inr(view.saved_paise ?? (view.first_quote_paise != null && current != null ? Math.max(0, view.first_quote_paise - current) : null))}</dd></div>
      </dl>
    </section>
  );
}

function OfferLadder({offers}: {offers: OfferStep[]}) {
  if (offers.length === 0) {
    return <section className="dt-card" aria-label="Offer history"><h2>Offers</h2><p className="dt-muted dt-small">No offers yet.</p></section>;
  }
  const prices = offers.map(o => o.price_paise);
  const max = Math.max(...prices), min = Math.min(...prices);
  const height = (p: number) => max === min ? 110 : 56 + ((p - min) / (max - min)) * 54; // px, design: 56–110
  return (
    <section className="dt-card" aria-labelledby="ng-offers-h">
      <h2 id="ng-offers-h">Offers</h2>
      <ol className="ng-ladder" style={{gridTemplateColumns: `repeat(${offers.length}, minmax(0, 1fr))`}}>
        {offers.map((o, i) => {
          const who = o.agreed ? 'Agreed' : o.by === 'seller' ? 'Seller' : 'You';
          return (
            <li key={i} className={'ng-bar-col' + (o.agreed ? ' is-agreed' : '')}>
              <span className="dt-sr">Round {i + 1}: {o.by === 'seller' ? 'seller offered' : 'your agent offered'}{o.agreed ? ', agreed at' : ''} </span>
              <span className="ng-bar-price">{inr(o.price_paise)}</span>
              <span className={`ng-bar ng-bar-${o.agreed ? 'agreed' : o.by}`} style={{height: Math.round(height(o.price_paise))}} aria-hidden="true" />
              <span className="ng-bar-who" aria-hidden="true">{who}</span>
            </li>
          );
        })}
      </ol>
      <div className="ng-legend" aria-hidden="true">
        <span><i className="ng-bar-seller" />Seller</span><span><i className="ng-bar-buyer" />Your agent</span><span><i className="ng-bar-agreed" />Agreed</span>
      </div>
    </section>
  );
}

function Conversation({messages, sellerName}: {messages: Message[]; sellerName: string}) {
  return (
    <section className="dt-card" aria-labelledby="ng-conv-h">
      <h2 id="ng-conv-h">Conversation between agents</h2>
      {messages.length === 0 ? <p className="dt-muted dt-small">The agents haven't spoken yet.</p> : (
        <ol className="ng-thread">
          {messages.map((m, i) => m.role === 'system' ? (
            <li key={i} className={'ng-system' + (m.blocked ? ' is-blocked' : '')}>
              {m.blocked && <Ban size={14} aria-hidden="true" />}
              <span>{m.text}</span>
              {m.link && <> · <a href={m.link} target="_blank" rel="noopener noreferrer">HashScan ↗<span className="dt-sr"> (opens in a new tab)</span></a></>}
            </li>
          ) : (
            <li key={i} className={`ng-msg ng-msg-${m.role}`}>
              <div className="ng-msg-who">{m.role === 'seller' ? sellerName : 'Your agent'}{m.at && <time dateTime={m.at} className="ng-msg-time">{clock(m.at)}</time>}</div>
              {m.text}
            </li>
          ))}
        </ol>
      )}
    </section>
  );
}

function NegotiationSkeleton() {
  return (
    <div className="ng-grid" aria-busy="true" aria-label="Loading negotiation">
      <div className="ng-sellers"><Skeleton h={18} w="60%" /><LoadingCard lines={3} h={130} /><LoadingCard lines={1} h={90} /></div>
      <div className="ng-main"><LoadingCard lines={1} h={100} /><LoadingCard lines={0} h={210} /><LoadingCard lines={5} h={300} /></div>
      <div className="ng-deal"><LoadingCard lines={4} h={240} /></div>
    </div>
  );
}
