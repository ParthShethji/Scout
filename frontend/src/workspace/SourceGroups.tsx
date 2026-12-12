import {useState, type KeyboardEvent} from 'react';
import {ArrowRight, LoaderCircle, ShieldCheck, Store} from 'lucide-react';
import {inr} from './api';
import {paths} from './router';
import type {AgentInfo, LocalGroup, LocalLine, Pick, QuickGroup, Receipt, TaskLine, TaskView} from './types';
import Watchers from './Watchers';
import {LOCAL_STATUS, cap, missLabel} from './workspaceUtil';
import './stripe.css';

export interface GroupActions {
  source: (lineId: string) => void;
  fillCart: () => void;
  confirm: (lineId: string) => void;
  dispute: (lineId: string) => void;
}

export function Busy({on}: {on: boolean}) {
  return on ? <LoaderCircle size={15} className="ws-spin" aria-hidden="true"/> : null;
}

/** Marks every Stripe amount: nothing here moves real money. */
export function SandboxTag() {
  return <span className="ws-sandbox" title="Stripe sandbox: no real money moves">sandbox</span>;
}

/** Says whether the plan / negotiation came from the model or from the built-in fallback. */
export function AgentBadge({kind, value}: {kind: 'plan' | 'negotiation'; value: AgentInfo['planner'] | AgentInfo['negotiator']}) {
  const model = value === 'model';
  if (value == null) return null;  // nothing has been negotiated yet: no badge
  return (
    <span className={'ws-agentbadge ' + (model ? 'ws-agentbadge--model' : 'ws-agentbadge--fallback')}
      title={model ? `This ${kind} was written by the AI model` : `The AI model was unavailable or its answer was rejected; Scout used its ${value === 'template' ? 'template' : 'rules'}`}>
      {kind === 'plan' ? 'Plan' : 'Negotiation'}: {model ? 'model' : value === 'template' ? 'template' : 'rules'}
    </span>
  );
}

/** One Stripe payment outcome with its sandbox dashboard link. */
export function ReceiptLine({r}: {r: Receipt}) {
  const ok = r.status === 'succeeded';
  const declined = r.status === 'declined';
  const who = r.kind === 'scout_seller' ? 'Scout seller' : 'Store stand-in';
  return (
    <span className={declined ? 'ws-receipt--declined' : undefined}>
      <strong>{who} payment {ok ? 'succeeded' : declined ? 'declined' : r.status}</strong> <SandboxTag/>
      {declined && r.decline_reason ? `. ${r.decline_reason}. Nothing was charged.` : r.summary ? `. ${r.summary}.` : '.'}
      {' '}<a className="ws-stripe-link" href={r.dashboard_url} target="_blank" rel="noopener noreferrer">View in Stripe ↗<span className="ws-sr"> ({r.payment_intent_id}, opens in a new tab)</span></a>
    </span>
  );
}

function Why({reason}: {reason?: string}) {
  return reason ? <p className="ws-why"><strong>Why this pick: </strong>{reason}</p> : null;
}

function Reconnect({provider}: {provider: string}) {
  const name = providerName(provider);
  return (
    <div className="ws-reconnect" role="alert">
      <span>Your {name} connection expired. Only {name} items are paused; everything else continues.</span>
      <a className="ws-btn" href={paths.onboarding()}>Reconnect {name}</a>
    </div>
  );
}

function LocalCard({taskId, line, reason, busy, actions, canConfirm, canDispute}: {
  taskId: string; line: LocalLine; reason?: string; busy: string | null; actions: GroupActions; canConfirm: boolean; canDispute: boolean;
}) {
  const st = LOCAL_STATUS[line.status] ?? {label: cap(line.status), tone: 'neutral' as const};
  const price = line.agreed_paise ?? line.quote_paise;
  const struck = line.agreed_paise != null && line.quote_paise != null && line.quote_paise !== line.agreed_paise ? line.quote_paise : null;
  const sourcing = busy === 'source:' + line.line_id;
  return (
    <article className="ws-card ws-line">
      <div className="ws-line__icon" aria-hidden="true"><Store size={24} strokeWidth={1.8}/></div>
      <div className="ws-line__body">
        <h3>{line.title}</h3>
        <span className="ws-muted ws-small">
          {line.seller && <>{line.seller.name}{' · '}
            {line.seller.verified
              ? <span className="ws-verified"><ShieldCheck size={13} aria-hidden="true"/>Verified agent{line.seller.agent_id ? ' #' + line.seller.agent_id : ''}</span>
              : <span>Not verified</span>}
            {line.detail && ' · '}</>}
          {line.detail}
        </span>
        <Why reason={reason}/>
      </div>
      <div className="ws-line__price">
        {struck != null && <span className="ws-strike" aria-label={`First quote ${inr(struck)}`}>{inr(struck)}</span>}
        {price != null
          ? <strong aria-label={line.agreed_paise != null ? `Agreed ${inr(price)}` : `Quote ${inr(price)}`}>{inr(price)}</strong>
          : <span className="ws-small ws-muted">Up to <strong className="ws-plain">{inr(line.budget_share_paise)}</strong></span>}
      </div>
      <span className={'ws-badge ws-badge--' + st.tone}>{st.label}</span>
      <div className="ws-line__actions">
        {line.status === 'planned' ? (
          <button className="ws-btn ws-btn--primary" disabled={!!busy} aria-busy={sourcing} onClick={() => actions.source(line.line_id)}>
            <Busy on={sourcing}/>{sourcing ? 'Finding sellers…' : 'Find sellers'}
          </button>
        ) : (
          <a className="ws-link" href={paths.negotiation(taskId, line.line_id)}>Open negotiation <ArrowRight size={14} aria-hidden="true"/></a>
        )}
        {line.status === 'held' && canConfirm && (
          <button className="ws-btn ws-btn--primary" disabled={!!busy} aria-busy={busy === 'confirm:' + line.line_id} onClick={() => actions.confirm(line.line_id)}>
            <Busy on={busy === 'confirm:' + line.line_id}/>Confirm delivery
          </button>
        )}
        {line.status === 'held' && canDispute && (
          <button className="ws-btn" disabled={!!busy} aria-busy={busy === 'dispute:' + line.line_id} onClick={() => actions.dispute(line.line_id)}>
            <Busy on={busy === 'dispute:' + line.line_id}/>Report a problem
          </button>
        )}
      </div>
    </article>
  );
}

function LocalSection({task, group, busy, actions}: {task: TaskView; group: LocalGroup; busy: string | null; actions: GroupActions}) {
  return (
    <section className="ws-group" aria-labelledby="ws-g-local">
      <h2 id="ws-g-local">Local businesses <span className="ws-group__sub">negotiated by your agent</span> <AgentBadge kind="negotiation" value={task.agent.negotiator}/></h2>
      {group.lines.length === 0
        ? <div className="ws-placeholder">Nothing in this task needs a local business.</div>
        : group.lines.map(l => <LocalCard key={l.line_id} taskId={task.task_id} line={l} reason={task.lines.find(x => x.line_id === l.line_id)?.reason} busy={busy} actions={actions}
            canConfirm={task.next_actions.includes('confirm_delivery')} canDispute={task.next_actions.includes('dispute')}/>)}
    </section>
  );
}

const providerName = (p: string) => p === 'zepto' ? 'Zepto' : p === 'instamart' ? 'Instamart' : p === 'shopify' ? 'Shopify stores' : cap(p);

function ItemCard({p, store, group}: {p: Pick; store: string; group: QuickGroup}) {
  const others = (p.alternatives ?? []).filter(a => a.unit_price_paise != null);
  const price = p.unit_price_paise;
  return (
    <li className={'ws-item' + (p.in_cart ? '' : ' ws-item--blocked')}>
      <div className="ws-chip__title">{p.title} ×{p.quantity}</div>
      <div className="ws-muted">{price != null ? inr(price * p.quantity) : 'Price at checkout'} · {store}{p.in_cart ? '' : ' · not in cart'}</div>
      {others.length > 0 && price != null && (
        <div className="ws-compare">
          {others.map(a => {
            const diff = (a.unit_price_paise as number) - price;
            return (
              <span key={a.provider}>{providerName(a.provider)}: {inr(a.unit_price_paise)}{' '}
                <span className={diff > 0 ? 'is-cheaper' : undefined}>{diff === 0 ? '(same)' : diff > 0 ? `(${providerName(p.provider ?? group.provider)} is ${inr(diff)} cheaper)` : `(${inr(-diff)} cheaper here)`}</span>
              </span>
            );
          })}
        </div>
      )}
      <Why reason={p.reason}/>
    </li>
  );
}

function QuickSection({task, group, busy, actions}: {task: TaskView; group: QuickGroup; busy: string | null; actions: GroupActions}) {
  const [tab, setTab] = useState<'zepto' | 'instamart'>('zepto');
  const providers: ('zepto' | 'instamart')[] = ['zepto', 'instamart'];
  const onTabKey = (e: KeyboardEvent<HTMLButtonElement>) => {
    const i = providers.indexOf(tab);
    const next = e.key === 'ArrowRight' ? (i + 1) % providers.length : e.key === 'ArrowLeft' ? (i + providers.length - 1) % providers.length
      : e.key === 'Home' ? 0 : e.key === 'End' ? providers.length - 1 : -1;
    if (next < 0) return;
    e.preventDefault(); setTab(providers[next]);
    document.getElementById('ws-qtab-' + providers[next])?.focus();
  };
  const pickProvider = (p: Pick) => p.provider ?? group.provider;
  const reconnect = (prov: string) => task.lines.some(l => l.tier === 'quick' && l.provider === prov && l.reconnect);
  const store = tab === 'zepto' ? (group.cart?.store_label || 'Zepto') : 'Instamart';
  const needsPick = group.lines.reduce((n, l) => n + l.misses.length, 0);
  const unsearched = group.lines.filter(l => !l.searched);
  const anySearched = group.lines.some(l => l.searched) || !!group.cart;
  const canFill = unsearched.length > 0 || task.next_actions.includes('fill_cart');
  const filling = busy === 'fill';
  const overBudget = group.lines.some(l => l.searched && !l.within_budget);
  const title = group.lines.map(l => l.title).join(' & ') || 'Quick commerce';
  const count = (prov: string) => group.lines.reduce((n, l) => n + l.picks.filter(p => pickProvider(p) === prov).length, 0);
  return (
    <section className="ws-group" aria-labelledby="ws-g-quick">
      <h2 id="ws-g-quick">Quick commerce <span className="ws-group__sub">Zepto · Instamart, compared item by item</span></h2>
      {group.lines.length === 0 ? <div className="ws-placeholder">Nothing in this task needs quick commerce.</div> : (
        <article className="ws-card ws-quick">
          <div className="ws-quick__head">
            <h3>{title}</h3>
            {needsPick > 0 && <span className="ws-badge ws-badge--held">{needsPick} {needsPick === 1 ? 'item needs' : 'items need'} a pick</span>}
            {overBudget && <span className="ws-badge ws-badge--refused">Over line budget</span>}
            {canFill && (
              <button className="ws-btn ws-btn--primary" disabled={!!busy} aria-busy={filling} onClick={actions.fillCart}>
                <Busy on={filling}/>{filling ? 'Filling cart…' : 'Fill cart'}
              </button>
            )}
            {anySearched && <a className="ws-link" href={paths.cart(task.task_id)}>Open cart <ArrowRight size={14} aria-hidden="true"/></a>}
          </div>
          <div className="ws-tabs" role="tablist" aria-label="Quick-commerce store">
            {providers.map(prov => (
              <button key={prov} type="button" role="tab" id={'ws-qtab-' + prov} className="ws-tab" aria-selected={tab === prov} aria-controls="ws-qpanel"
                tabIndex={tab === prov ? 0 : -1} onKeyDown={onTabKey} onClick={() => setTab(prov)}>{providerName(prov)} ({count(prov)})</button>
            ))}
          </div>
          <div id="ws-qpanel" role="tabpanel" aria-labelledby={'ws-qtab-' + tab} className="ws-stack">
            {reconnect(tab) && <Reconnect provider={tab}/>}
            <ul className="ws-items" aria-label={`${providerName(tab)} items`}>
              {group.lines.flatMap(l => [
                ...l.picks.filter(p => pickProvider(p) === tab).map(p => <ItemCard key={l.line_id + p.product_variant_id} p={p} store={store} group={group}/>),
                ...(tab === 'zepto' ? l.misses.map(m => (
                  <li key={l.line_id + 'miss' + m.phrase} className="ws-chip ws-chip--miss">
                    <div className="ws-chip__title">{cap(m.phrase)}</div>
                    <div className="ws-chip__warn">{missLabel(m.reason)}</div>
                  </li>
                )) : []),
                ...(tab === 'zepto' && !l.searched ? [(
                  <li key={l.line_id + 'todo'} className="ws-chip ws-chip--todo">
                    <div className="ws-chip__title">{l.title}</div>
                    <div className="ws-muted">Not searched yet{l.optional ? ' · optional' : ''}</div>
                  </li>
                )] : []),
              ])}
            </ul>
            {count(tab) === 0 && (tab === 'instamart' || !group.lines.some(l => !l.searched || l.misses.length)) && (
              <p className="ws-muted ws-small">Nothing from {providerName(tab)} in this task.</p>
            )}
          </div>
        </article>
      )}
    </section>
  );
}

function EcomSection({lines}: {lines: TaskLine[]}) {
  const stale = lines.filter(l => l.reconnect);
  return (
    <section className="ws-group" aria-labelledby="ws-g-ecom">
      <h2 id="ws-g-ecom">Online stores <span className="ws-group__sub">Shopify stores · ships in days</span></h2>
      {lines.length === 0 ? <div className="ws-placeholder">Nothing in this task needs an online store.</div> : (
        <article className="ws-card ws-quick">
          {stale.length > 0 && <Reconnect provider="shopify"/>}
          <ul className="ws-items" aria-label="Online-store items">
            {lines.map(l => (
              <li key={l.line_id} className={'ws-item' + (l.reconnect ? ' ws-item--blocked' : '')}>
                <div className="ws-chip__title">{l.title}{l.quantity && l.quantity > 1 ? ` ×${l.quantity}` : ''}</div>
                <div className="ws-muted">{l.unit_price_paise != null ? inr(l.unit_price_paise * (l.quantity ?? 1)) : 'Price at checkout'} · {providerName(l.provider)}{l.reconnect ? ' · paused' : ''}</div>
                <Why reason={l.reason}/>
              </li>
            ))}
          </ul>
        </article>
      )}
    </section>
  );
}

export default function SourceGroups({task, busy, actions}: {task: TaskView; busy: string | null; actions: GroupActions}) {
  return (
    <>
      <div className="ws-agentbar" aria-label="How this task was made">
        <AgentBadge kind="plan" value={task.agent.planner}/>
        <AgentBadge kind="negotiation" value={task.agent.negotiator}/>
      </div>
      {task.groups.map(g =>
        g.source === 'local' ? <LocalSection key="local" task={task} group={g} busy={busy} actions={actions}/>
          : g.source === 'quick_commerce' ? <QuickSection key="quick" task={task} group={g} busy={busy} actions={actions}/>
            : <EcomSection key="ecom" lines={task.lines.filter(l => l.tier === 'ecommerce')}/>)}
      <Watchers/>
    </>
  );
}
