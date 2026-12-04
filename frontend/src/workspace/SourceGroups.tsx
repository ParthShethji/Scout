import {ArrowRight, LoaderCircle, ShieldCheck, Store} from 'lucide-react';
import {inr, usdc} from './api';
import {paths} from './router';
import type {EcommerceGroup, LocalGroup, LocalLine, QuickGroup, TaskView} from './types';
import {LOCAL_STATUS, cap, missLabel} from './workspaceUtil';

export interface GroupActions {
  source: (lineId: string) => void;
  fillCart: () => void;
  confirm: (lineId: string) => void;
  dispute: (lineId: string) => void;
}

export function Busy({on}: {on: boolean}) {
  return on ? <LoaderCircle size={15} className="ws-spin" aria-hidden="true"/> : null;
}

function LocalCard({taskId, line, busy, actions, canConfirm, canDispute}: {
  taskId: string; line: LocalLine; busy: string | null; actions: GroupActions; canConfirm: boolean; canDispute: boolean;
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
      </div>
      <div className="ws-line__price">
        {struck != null && <span className="ws-strike" aria-label={`First quote ${inr(struck)}`}>{inr(struck)}</span>}
        {price != null
          ? <strong aria-label={line.agreed_paise != null ? `Agreed ${inr(price)}` : `Quote ${inr(price)}`}>{inr(price)}</strong>
          : <span className="ws-small ws-muted">Up to <strong className="ws-plain">{inr(line.budget_share_paise)}</strong></span>}
        {line.usdc_units != null && <span className="ws-tiny ws-muted">{usdc(line.usdc_units)}</span>}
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
      <h2 id="ws-g-local">Local sellers <span className="ws-group__sub">negotiated by your agent</span></h2>
      {group.lines.length === 0
        ? <div className="ws-placeholder">Nothing in this task needs a local seller.</div>
        : group.lines.map(l => <LocalCard key={l.line_id} taskId={task.task_id} line={l} busy={busy} actions={actions}
            canConfirm={task.next_actions.includes('confirm_delivery')} canDispute={task.next_actions.includes('dispute')}/>)}
    </section>
  );
}

const providerName = (p: string) => p === 'zepto' ? 'Zepto' : p === 'instamart' ? 'Instamart' : cap(p);

function QuickSection({task, group, busy, actions}: {task: TaskView; group: QuickGroup; busy: string | null; actions: GroupActions}) {
  const compare = group.cart?.compare ?? [];
  const sub = [providerName(group.provider), ...compare.map(c => providerName(c.provider))].join(' · ') + (compare.length ? ', compared' : '');
  const store = group.cart?.store_label || providerName(group.provider);
  const needsPick = group.lines.reduce((n, l) => n + l.misses.length, 0);
  const unsearched = group.lines.filter(l => !l.searched);
  const anySearched = group.lines.some(l => l.searched) || !!group.cart;
  const canFill = unsearched.length > 0 || task.next_actions.includes('fill_cart');
  const filling = busy === 'fill';
  const overBudget = group.lines.some(l => l.searched && !l.within_budget);
  const title = group.lines.map(l => l.title).join(' & ') || 'Quick commerce';
  return (
    <section className="ws-group" aria-labelledby="ws-g-quick">
      <h2 id="ws-g-quick">Quick commerce <span className="ws-group__sub">{sub}</span></h2>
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
          <ul className="ws-chips" aria-label="Items">
            {group.lines.flatMap(l => [
              ...l.picks.map(p => (
                <li key={l.line_id + p.product_variant_id} className="ws-chip">
                  <div className="ws-chip__title">{p.title} ×{p.quantity}</div>
                  <div className="ws-muted">{p.unit_price_paise != null ? inr(p.unit_price_paise * p.quantity) : 'Price at checkout'} · {store}</div>
                </li>
              )),
              ...l.misses.map(m => (
                <li key={l.line_id + 'miss' + m.phrase} className="ws-chip ws-chip--miss">
                  <div className="ws-chip__title">{cap(m.phrase)}</div>
                  <div className="ws-chip__warn">{missLabel(m.reason)}</div>
                </li>
              )),
              ...(!l.searched ? [(
                <li key={l.line_id + 'todo'} className="ws-chip ws-chip--todo">
                  <div className="ws-chip__title">{l.title}</div>
                  <div className="ws-muted">Not searched yet{l.optional ? ' · optional' : ''}</div>
                </li>
              )] : []),
            ])}
          </ul>
        </article>
      )}
    </section>
  );
}

function EcomSection(_: {group: EcommerceGroup}) {
  return (
    <section className="ws-group" aria-labelledby="ws-g-ecom">
      <h2 id="ws-g-ecom">E-commerce <span className="ws-group__sub">later</span></h2>
      <div className="ws-placeholder">Lines that need days, not minutes, will appear here with their own cart. Nothing in this task needs it.</div>
    </section>
  );
}

export default function SourceGroups({task, busy, actions}: {task: TaskView; busy: string | null; actions: GroupActions}) {
  return <>{task.groups.map(g =>
    g.source === 'local' ? <LocalSection key="local" task={task} group={g} busy={busy} actions={actions}/>
      : g.source === 'quick_commerce' ? <QuickSection key="quick" task={task} group={g} busy={busy} actions={actions}/>
        : <EcomSection key="ecom" group={g}/>)}</>;
}
