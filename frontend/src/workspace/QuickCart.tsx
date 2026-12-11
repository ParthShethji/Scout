// Screen 3 · Quick-commerce cart (#/tasks/:id/cart). Workstream C.
import React, {useState} from 'react';
import {LoaderCircle, Minus, Plus, Search, ShoppingBasket} from 'lucide-react';
import {inr, tasksApi} from './api';
import type {Cart, Miss, Pick, QuickGroup, QuickLine, TaskView} from './types';
import {DetailFrame, DetailProps, ErrorBanner, LoadingCard, Tabs, describeError, useLoad} from './detail-ui';
import './cart.css';
import './stripe.css';

type View = 'zepto' | 'instamart' | 'compare';
/** Optional product fields a miss may carry so "Add anyway" can add it (not in types.ts yet — see report). */
type MissWithItem = Miss;

const PROVIDER_NAME: Record<string, string> = {zepto: 'Zepto', instamart: 'Instamart', blinkit: 'Blinkit'};
const providerName = (p: string) => PROVIDER_NAME[p] ?? p.charAt(0).toUpperCase() + p.slice(1);

function quickGroup(task: TaskView | null): QuickGroup | null {
  const g = task?.groups.find(x => x.source === 'quick_commerce');
  return g && g.source === 'quick_commerce' ? g : null;
}

function joinTitles(lines: QuickLine[]): string {
  if (lines.length === 0) return 'Quick commerce';
  if (lines.length > 3) return 'Quick-commerce items';
  return lines.map(l => l.title).join(' · ');
}

/** Apply a quantity change to a task locally (optimistic update). */
function withQuantity(task: TaskView, pick: Pick, quantity: number): TaskView {
  const next: TaskView = structuredClone(task);
  const g = quickGroup(next);
  if (!g) return next;
  for (const l of g.lines) for (const p of l.picks) {
    if (p.product_variant_id === pick.product_variant_id && p.store_product_id === pick.store_product_id) { p.quantity = quantity; p.in_cart = quantity > 0; }
  }
  if (g.cart) {
    const items = g.cart.items.filter(i => !(i.product_variant_id === pick.product_variant_id && i.store_product_id === pick.store_product_id));
    if (quantity > 0) items.push({product_variant_id: pick.product_variant_id, store_product_id: pick.store_product_id, name: pick.title, quantity, unit_price_paise: pick.unit_price_paise});
    g.cart.items = items;
    g.cart.subtotal_paise = items.some(i => i.unit_price_paise == null) ? null : items.reduce((s, i) => s + (i.unit_price_paise ?? 0) * i.quantity, 0);
  }
  return next;
}

export default function QuickCart({taskId, navigate}: DetailProps) {
  const load = useLoad(() => tasksApi.get(taskId), [taskId]);
  const task = load.data;
  const group = quickGroup(task);
  const cart = group?.cart ?? null;
  const [view, setView] = useState<View>('zepto');
  const [busy, setBusy] = useState<string | null>(null);
  const [actionError, setActionError] = useState<{code: string; message: string} | null>(null);

  const run = async (key: string, fn: () => Promise<TaskView>, optimistic?: TaskView) => {
    if (!task) return;
    const before = task;
    setBusy(key); setActionError(null);
    if (optimistic) load.setData(optimistic);
    try { load.setData(await fn()); }
    catch (e) { if (optimistic) load.setData(before); setActionError(describeError(e)); }
    finally { setBusy(null); }
  };

  const setQty = (pick: Pick, quantity: number) => {
    if (!task || quantity < 0) return;
    void run('qty:' + pick.product_variant_id, () => tasksApi.setItem(taskId, {
      product_variant_id: pick.product_variant_id, store_product_id: pick.store_product_id, quantity}), withQuantity(task, pick, quantity));
  };
  const fill = (lineId: string) => run('fill:' + lineId, () => tasksApi.fillCart(taskId));
  const skip = (lineId: string, phrase: string) => run('skip:' + lineId + ':' + phrase, () => tasksApi.skip(taskId, lineId, phrase));
  const addMiss = (lineId: string, m: MissWithItem) => {
    if (!m.product_variant_id || !m.store_product_id) return;
    void run('add:' + lineId + ':' + m.phrase, () => tasksApi.setItem(taskId, {
      product_variant_id: m.product_variant_id!, store_product_id: m.store_product_id!, quantity: m.quantity ?? 1}));
  };

  const lines = group?.lines ?? [];
  const searchedLines = lines.filter(l => l.searched || !l.optional);
  const zeptoName = cart?.store_label && cart.store_label !== 'Zepto' ? `Zepto · ${cart.store_label}` : 'Zepto';
  const others = cart?.compare ?? [];
  const instamart = others.find(c => c.provider === 'instamart');

  return (
    <DetailFrame taskId={taskId} taskTitle={task?.title ?? null} current="Quick commerce" navigate={navigate} wide>
      {load.error && <ErrorBanner message={load.error} onRetry={() => load.reload()} />}
      {task?.lines.filter(l => l.tier === 'quick' && l.reconnect).map(l => (
        <div key={l.line_id} className="ws-reconnect" role="alert">
          <span>Your {providerName(l.provider)} connection expired. Only {providerName(l.provider)} items are paused.</span>
          <a className="dt-btn" href="#/onboarding">Reconnect {providerName(l.provider)}</a>
        </div>
      ))}
      {actionError && <ActionError err={actionError} onDismiss={() => setActionError(null)} />}
      {load.loading && !task ? <CartSkeleton /> : !task ? null : !group || lines.length === 0 ? (
        <div className="dt-card dt-empty"><ShoppingBasket size={28} aria-hidden="true" /><p>Nothing in this task comes from quick commerce.</p></div>
      ) : (
        <div className="qc-grid">
          <main className="qc-main" aria-label="Quick-commerce lines">
            <div className="qc-head">
              <div className="qc-title">
                <h1>{joinTitles(lines)}</h1>
                <span className="dt-muted">{cart?.delivery_note || 'Delivered by Zepto to the address on your Zepto account'}{cart?.store_label ? ` · ${cart.store_label}` : ''}</span>
              </div>
              <Tabs<View> label="Store" idBase="qc" value={view} onChange={setView} options={[
                {value: 'zepto', label: <>Zepto · {inr(cart?.subtotal_paise)}</>},
                ...(instamart ? [{value: 'instamart' as View, label: <>Instamart · {inr(instamart.subtotal_paise)}</>}] : []),
                {value: 'compare', label: 'Compare'},
              ]} />
            </div>
            <div id="qc-panel" role="tabpanel" aria-labelledby={`qc-tab-${view}`} className="qc-panel">
              {view === 'zepto' ? (
                <>
                  {searchedLines.map(l => l.searched
                    ? <LineSection key={l.line_id} line={l} busy={busy} onQty={setQty} onSkip={skip} onAdd={addMiss} />
                    : <SearchCard key={l.line_id} line={l} busy={busy === 'fill:' + l.line_id} onSearch={() => fill(l.line_id)} />)}
                  {lines.filter(l => l.optional && !l.searched).map(l =>
                    <SearchCard key={l.line_id} line={l} busy={busy === 'fill:' + l.line_id} onSearch={() => fill(l.line_id)} />)}
                </>
              ) : (
                <ComparePanel cart={cart} provider={view === 'instamart' ? 'instamart' : null} />
              )}
            </div>
          </main>
          <aside className="qc-aside" aria-label="Cart summary">
            <section className="dt-card dt-card-strong">
              <div className="qc-sum-head"><h2 className="qc-h-lg">Your Zepto cart</h2>
                {cart && <span className={'dt-badge' + (busy?.startsWith('qty:') ? ' dt-badge-neutral' : '')}>{busy?.startsWith('qty:') ? 'Syncing…' : cart.store_label || 'Synced'}</span>}
              </div>
              {!cart ? <p className="dt-small dt-muted">No cart yet. Search a line to build one.</p> : (
                <>
                  <div className="dt-row"><span>Items</span><span>{cart.items.reduce((n, i) => n + i.quantity, 0)} · {inr(cart.subtotal_paise)}</span></div>
                  <div className="dt-row"><span>Delivery &amp; fees</span><span>shown by Zepto</span></div>
                  <div className="dt-row qc-subtotal"><span>Subtotal</span><span>{inr(cart.subtotal_paise)}</span></div>
                  <a href={`#/tasks/${encodeURIComponent(taskId)}`} className="dt-btn dt-btn-primary"
                    aria-disabled={cart.items.length === 0 || undefined}
                    onClick={e => { e.preventDefault(); if (cart.items.length) navigate(`#/tasks/${encodeURIComponent(taskId)}`); }}>Add to approval</a>
                  <span className="dt-small dt-muted qc-note">{cart.fees_note} Scout never places the order without your approval of exactly these items.</span>
                </>
              )}
            </section>
            {cart && others.length > 0 && <PriceCheck cart={cart} zeptoName={zeptoName} />}
          </aside>
        </div>
      )}
    </DetailFrame>
  );
}

function ActionError({err, onDismiss}: {err: {code: string; message: string}; onDismiss: () => void}) {
  if (err.code === 'zepto_session_expired' || err.code === 'delivery_address_required') {
    return (
      <div className="dt-notice qc-guidance" role="alert">
        <strong>{err.code === 'zepto_session_expired' ? 'Reconnect Zepto' : 'Zepto needs a delivery address'}</strong>
        <span>{err.message}</span>
        <button type="button" className="dt-btn dt-btn-ghost" onClick={onDismiss}>Dismiss</button>
      </div>
    );
  }
  return <ErrorBanner message={err.message} onDismiss={onDismiss} />;
}

function LineSection({line, busy, onQty, onSkip, onAdd}: {
  line: QuickLine; busy: string | null; onQty: (p: Pick, q: number) => void;
  onSkip: (lineId: string, phrase: string) => void; onAdd: (lineId: string, m: MissWithItem) => void;
}) {
  const used = line.planned_paise ?? line.picks.filter(p => p.in_cart).reduce((s, p) => s + (p.unit_price_paise ?? 0) * p.quantity, 0);
  const pct = line.budget_share_paise > 0 ? Math.min(100, Math.round((used / line.budget_share_paise) * 100)) : 0;
  const headId = 'qc-line-' + line.line_id;
  return (
    <section className="qc-line" aria-labelledby={headId}>
      <div className="qc-line-head">
        <h2 id={headId}>{line.title}{line.optional && <span className="qc-optional">optional</span>}</h2>
        <div className="qc-budget">
          <span>Line budget {inr(line.budget_share_paise)}</span>
          <span className={'qc-bar' + (line.within_budget ? '' : ' is-over')} role="meter" aria-label={`${line.title} budget used`}
            aria-valuemin={0} aria-valuemax={line.budget_share_paise / 100} aria-valuenow={Math.min(used, line.budget_share_paise) / 100}
            aria-valuetext={`${inr(used)} of ${inr(line.budget_share_paise)}`}><span style={{width: pct + '%'}} /></span>
          <span>{inr(used)} used</span>
        </div>
      </div>
      {line.picks.length === 0 && line.misses.length === 0 && <p className="qc-empty">Nothing found for this line yet.</p>}
      <ul className="qc-rows">
        {line.picks.map(p => <PickRow key={p.product_variant_id + p.store_product_id} p={p} busy={busy === 'qty:' + p.product_variant_id} onQty={onQty} />)}
        {line.misses.map(m => <MissRow key={m.phrase + m.reason} lineId={line.line_id} m={m} busy={busy} onSkip={onSkip} onAdd={onAdd} />)}
      </ul>
    </section>
  );
}

function PickRow({p, busy, onQty}: {p: Pick; busy: boolean; onQty: (p: Pick, q: number) => void}) {
  const total = p.unit_price_paise == null ? null : p.unit_price_paise * p.quantity;
  return (
    <li className="qc-row">
      <span className="qc-thumb" aria-hidden="true"><ShoppingBasket size={20} /></span>
      <div className="qc-row-text">
        <strong>{p.title}</strong>
        <span className="dt-muted">For “{p.phrase}” · {inr(p.unit_price_paise)}{p.quantity > 1 ? ' each' : ''}</span>
        {p.reason && <span className="ws-why"><strong>Why this pick: </strong>{p.reason}</span>}
      </div>
      {p.in_cart && p.quantity > 0 ? (
        <div className="qc-stepper" role="group" aria-label={`Quantity of ${p.title}`}>
          <button type="button" aria-label={p.quantity === 1 ? `Remove ${p.title}` : `One fewer ${p.title}`} onClick={() => onQty(p, p.quantity - 1)} disabled={busy}><Minus size={16} aria-hidden="true" /></button>
          <span aria-live="polite">{p.quantity}</span>
          <button type="button" aria-label={`One more ${p.title}`} onClick={() => onQty(p, p.quantity + 1)} disabled={busy}><Plus size={16} aria-hidden="true" /></button>
        </div>
      ) : (
        <button type="button" className="dt-btn" onClick={() => onQty(p, Math.max(1, p.quantity))} disabled={busy} aria-busy={busy}>Add</button>
      )}
      <strong className="qc-price">{p.in_cart ? inr(total) : <span className="dt-muted">—</span>}</strong>
    </li>
  );
}

const MISS_TEXT: Record<string, string> = {
  no_match: 'Nothing close enough in the store',
  over_budget: "Above this line's budget",
  out_of_stock: 'Out of stock right now',
  quantity_limit: 'The store limits how many you can buy',
};

function MissRow({lineId, m, busy, onSkip, onAdd}: {
  lineId: string; m: MissWithItem; busy: string | null; onSkip: (lineId: string, phrase: string) => void; onAdd: (lineId: string, m: MissWithItem) => void;
}) {
  const skipping = busy === 'skip:' + lineId + ':' + m.phrase;
  const adding = busy === 'add:' + lineId + ':' + m.phrase;
  const canAdd = !!(m.product_variant_id && m.store_product_id);
  const tipId = `qc-tip-${lineId}-${m.phrase}`.replace(/\W+/g, '-');
  const price = m.unit_price_paise != null ? `${inr(m.unit_price_paise * (m.quantity ?? 1))} — ` : '';
  return (
    <li className="qc-row qc-miss">
      <span className="qc-thumb qc-thumb-miss" aria-hidden="true">{m.reason === 'no_match' ? '?' : '!'}</span>
      <div className="qc-row-text">
        <strong>{m.title ?? m.phrase.charAt(0).toUpperCase() + m.phrase.slice(1)}{m.quantity && m.quantity > 1 ? ` ×${m.quantity}` : ''}</strong>
        <span className="qc-miss-why">{m.reason === 'over_budget' ? price : ''}{MISS_TEXT[m.reason] ?? m.reason.replace(/_/g, ' ')}</span>
      </div>
      <div className="qc-miss-actions">
        {m.reason === 'no_match' ? (
          <span className="qc-tip-wrap">
            <button type="button" className="dt-btn qc-btn-warn" aria-disabled="true" aria-describedby={tipId} onClick={e => e.preventDefault()}>Pick one</button>
            <span role="tooltip" id={tipId} className="qc-tip">Choosing from alternatives is coming soon</span>
          </span>
        ) : m.reason === 'over_budget' ? (
          canAdd ? (
            <button type="button" className="dt-btn qc-btn-warn" onClick={() => onAdd(lineId, m)} disabled={!!busy} aria-busy={adding}>
              {adding && <LoaderCircle size={14} className="dt-spin" aria-hidden="true" />}Add anyway</button>
          ) : (
            <span className="qc-tip-wrap">
              <button type="button" className="dt-btn qc-btn-warn" aria-disabled="true" aria-describedby={tipId} onClick={e => e.preventDefault()}>Add anyway</button>
              <span role="tooltip" id={tipId} className="qc-tip">Coming soon — the store hasn't shared this item yet</span>
            </span>
          )
        ) : null}
        <button type="button" className="dt-btn dt-btn-ghost" onClick={() => onSkip(lineId, m.phrase)} disabled={!!busy} aria-busy={skipping}
          aria-label={`Skip ${m.phrase}`}>{skipping && <LoaderCircle size={14} className="dt-spin" aria-hidden="true" />}Skip</button>
      </div>
    </li>
  );
}

function SearchCard({line, busy, onSearch}: {line: QuickLine; busy: boolean; onSearch: () => void}) {
  return (
    <section className="dt-card qc-search" aria-label={line.title}>
      <h2>{line.title}{line.optional && <span className="qc-optional">optional</span>}</h2>
      <span className="dt-muted qc-search-note">Not searched yet · {inr(line.budget_share_paise)} budget</span>
      <button type="button" className="dt-btn" onClick={onSearch} disabled={busy} aria-busy={busy}>
        {busy ? <LoaderCircle size={16} className="dt-spin" aria-hidden="true" /> : <Search size={16} aria-hidden="true" />}{busy ? 'Searching…' : 'Search these'}
      </button>
    </section>
  );
}

function ComparePanel({cart, provider}: {cart: Cart | null; provider: string | null}) {
  if (!cart) return <div className="dt-card dt-empty">Build the Zepto cart first; prices from other stores are compared against it.</div>;
  const rows = [{provider: 'zepto', subtotal_paise: cart.subtotal_paise}, ...cart.compare];
  const priced = rows.filter(r => r.subtotal_paise != null) as {provider: string; subtotal_paise: number}[];
  const best = priced.length ? Math.min(...priced.map(r => r.subtotal_paise)) : null;
  return (
    <section className="dt-card" aria-label={provider ? providerName(provider) : 'Compare stores'}>
      {provider && (
        <p className="dt-notice qc-compare-note">
          {providerName(provider)} prices are for the same items. Each store is paid separately, to its sandbox stand-in.
        </p>
      )}
      <table className="qc-compare">
        <caption className="dt-sr">Same items, subtotal by store</caption>
        <thead><tr><th scope="col">Store</th><th scope="col">Same items</th><th scope="col"><span className="dt-sr">Note</span></th></tr></thead>
        <tbody>
          {rows.map(r => (
            <tr key={r.provider} className={r.provider === provider ? 'is-current' : ''}>
              <th scope="row">{providerName(r.provider)}</th>
              <td>{inr(r.subtotal_paise)}</td>
              <td>{r.subtotal_paise != null && r.subtotal_paise === best ? <span className="dt-badge">Cheapest</span> : r.subtotal_paise == null ? <span className="dt-muted dt-small">Not available</span> : null}</td>
            </tr>
          ))}
        </tbody>
      </table>
      <p className="dt-small dt-muted">{cart.fees_note}</p>
    </section>
  );
}

function PriceCheck({cart, zeptoName}: {cart: Cart; zeptoName: string}) {
  const priced = cart.compare.filter(c => c.subtotal_paise != null) as {provider: string; subtotal_paise: number}[];
  const cheapestOther = priced.length ? priced.reduce((a, b) => (b.subtotal_paise < a.subtotal_paise ? b : a)) : null;
  let verdict: React.ReactNode = null;
  if (cart.subtotal_paise != null && cheapestOther) {
    const diff = cheapestOther.subtotal_paise - cart.subtotal_paise;
    verdict = diff > 0 ? <span className="qc-verdict">Zepto is {inr(diff)} cheaper for the same items.</span>
      : diff < 0 ? <span className="qc-verdict is-worse">{providerName(cheapestOther.provider)} is {inr(-diff)} cheaper for the same items.</span>
      : <span className="qc-verdict">Same price on {providerName(cheapestOther.provider)}.</span>;
  }
  return (
    <section className="dt-card" aria-labelledby="qc-pc-h">
      <h2 id="qc-pc-h" className="qc-h-sm">Price check</h2>
      <div className="dt-row qc-row-strong"><span>{zeptoName}</span><strong>{inr(cart.subtotal_paise)}</strong></div>
      {cart.compare.map(c => <div key={c.provider} className="dt-row"><span>{providerName(c.provider)}</span><span className="dt-muted">{inr(c.subtotal_paise)}</span></div>)}
      {verdict}
    </section>
  );
}

function CartSkeleton() {
  return (
    <div className="qc-grid" aria-busy="true" aria-label="Loading cart">
      <div className="qc-main"><LoadingCard lines={1} h={80} /><LoadingCard lines={4} h={260} /><LoadingCard lines={1} h={80} /></div>
      <div className="qc-aside"><LoadingCard lines={4} h={240} /><LoadingCard lines={2} h={120} /></div>
    </div>
  );
}

