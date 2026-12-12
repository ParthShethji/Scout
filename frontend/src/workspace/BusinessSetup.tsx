// Business setup at #/business: details -> catalog (CSV upload) -> persona -> payout (Stripe hosted onboarding).
// Floors are write-only: the server never returns one, and this screen never renders one after a save.
import {useCallback, useEffect, useState} from 'react';
import {ArrowLeft, Check, CircleAlert, LoaderCircle, Upload} from 'lucide-react';
import {inr} from './api';
import {paths} from './router';
import {Brand} from './TopBar';
import './business.css';

export interface BusinessView {
  business_id: string; name: string; city: string; status: string; persona: string; catalog_count: number;
  payout: {connected: boolean}; steps: {details: boolean; catalog: boolean; persona: boolean; payout: boolean};
}
export interface CatalogItem {listing_id: string; title: string; category: string; price_paise: number; price_inr: string; stock: number}
export interface RowError {row: number; errors: string[]}

export const CSV_COLUMNS = 'title, category, price_inr, floor_inr, stock';
export const MAX_FILE_BYTES = 1_000_000;
export const PERSONA_MAX = 500;

class BizError extends Error {constructor(message: string, public status: number, public rows: RowError[] = []) {super(message);}}

async function call<T>(path: string, method = 'GET', body?: unknown, raw?: string): Promise<T> {
  const r = await fetch('/api/business' + path, {
    method,
    headers: raw !== undefined ? {'Content-Type': 'text/csv'} : body === undefined ? {} : {'Content-Type': 'application/json'},
    body: raw !== undefined ? raw : body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) {
    const d = (data as {detail?: {message?: string; errors?: RowError[]}}).detail;
    throw new BizError(d?.message ?? (r.status >= 500 ? "Scout's server isn't responding. Try again in a moment." : 'Something went wrong.'), r.status, d?.errors ?? []);
  }
  return data as T;
}

export const businessApi = {
  me: () => call<BusinessView>('/me'),
  signup: (name: string, city: string) => call<BusinessView>('', 'POST', {name, city}),
  update: (name: string, city: string) => call<BusinessView>('/me', 'PUT', {name, city}),
  catalog: () => call<{items: CatalogItem[]}>('/me/catalog'),
  importCsv: (text: string) => call<{imported: number}>('/me/catalog/import', 'POST', undefined, text),
  persona: (persona: string) => call<{persona: string}>('/me/persona', 'PUT', {persona}),
  payout: () => call<{url: string}>('/me/payout', 'POST'),
};

const STEPS = [['details', 'Details'], ['catalog', 'Catalog'], ['persona', 'Persona'], ['payout', 'Payout']] as const;
type Step = typeof STEPS[number][0];

export function RowErrorTable({rows}: {rows: RowError[]}) {
  if (rows.length === 0) return null;
  return (
    <table className="bz__table" aria-label="Rows to fix">
      <thead><tr><th scope="col">Row</th><th scope="col">What to fix</th></tr></thead>
      <tbody>{rows.map(r => <tr key={r.row}><td>{r.row}</td><td>{r.errors.join('; ')}</td></tr>)}</tbody>
    </table>
  );
}

export default function BusinessSetup() {
  const [biz, setBiz] = useState<BusinessView | null>(null);
  const [loading, setLoading] = useState(true);
  const [step, setStep] = useState<Step>('details');
  const [error, setError] = useState<string | null>(null);
  const [rowErrors, setRowErrors] = useState<RowError[]>([]);
  const [busy, setBusy] = useState(false);
  const [name, setName] = useState('');
  const [city, setCity] = useState('Bengaluru');
  const [items, setItems] = useState<CatalogItem[]>([]);
  const [persona, setPersona] = useState('');
  const [note, setNote] = useState<string | null>(null);

  const loadCatalog = useCallback(() => businessApi.catalog().then(c => setItems(c.items)).catch(() => undefined), []);
  useEffect(() => {
    // Stripe sends the business back to #/business?payout=return (finished or paused) or ?payout=refresh (link expired).
    const back = new URLSearchParams(location.hash.split('?')[1] ?? '').get('payout');
    businessApi.me().then(b => {
      setBiz(b); setName(b.name); setCity(b.city); setPersona(b.persona); loadCatalog();
      if (back) {
        setStep('payout');
        setNote(back === 'return' ? 'Welcome back from Stripe. We are checking your payout setup.' : 'That Stripe link expired. Open it again to continue.');
      } else if (b.steps.details) setStep('catalog');
    })
      .catch(e => { if (!(e instanceof BizError && e.status === 404)) setError((e as Error).message); })
      .finally(() => setLoading(false));
  }, [loadCatalog]);

  const run = async (fn: () => Promise<void>) => {
    setBusy(true); setError(null); setNote(null);
    try { await fn(); } catch (e) { setError((e as Error).message); if (e instanceof BizError) setRowErrors(e.rows); } finally { setBusy(false); }
  };

  const saveDetails = () => run(async () => {
    const b = biz ? await businessApi.update(name, city) : await businessApi.signup(name, city);
    setBiz(b); setStep('catalog');
  });

  const onFile = (file: File | undefined) => file && run(async () => {
    setRowErrors([]);
    if (file.size > MAX_FILE_BYTES) throw new BizError('That file is too large (limit 1 MB).', 413);
    const out = await businessApi.importCsv(await file.text());
    setNote(`Imported ${out.imported} items. Floors are saved privately and are never shown again.`);
    await loadCatalog(); setBiz(await businessApi.me());
  });

  const savePersona = () => run(async () => {
    const out = await businessApi.persona(persona);
    setPersona(out.persona); setBiz(await businessApi.me()); setNote('Persona saved.'); setStep('payout');
  });

  const openPayout = () => run(async () => {
    const {url} = await businessApi.payout();
    window.location.assign(url); // Stripe's hosted onboarding; test details are accepted in the sandbox
  });

  if (loading) return <div className="ws-empty"><LoaderCircle className="ws-spin" aria-hidden="true"/> Loading…</div>;
  return (
    <div className="bz">
      <header className="ws-topbar">
        <Brand/>
        <span>Business setup</span>
        <a className="ws-link" href={paths.home()}><ArrowLeft size={15} aria-hidden="true"/>Back to your tasks</a>
      </header>
      <ol className="bz__steps" aria-label="Setup steps">
        {STEPS.map(([id, label], i) => (
          <li key={id}>
            <button type="button" aria-current={id === step ? 'step' : undefined} disabled={id !== 'details' && !biz} onClick={() => setStep(id)}>
              {biz?.steps[id] ? <Check size={14} aria-hidden="true"/> : null} {i + 1}. {label}
            </button>
          </li>
        ))}
      </ol>
      {biz?.status === 'probation' && <p className="ws-note" role="status">Probation: not yet visible to buyers. Finish Stripe payout setup to go live.</p>}
      {error && <div className="ws-banner bz__err" role="alert"><CircleAlert size={16} aria-hidden="true"/> {error}</div>}
      {note && <p className="ws-note" role="status">{note}</p>}

      {step === 'details' && (
        <section className="bz__card" aria-labelledby="bz-details">
          <h1 id="bz-details" className="ws-dialog__h1 ws-dialog__h1--sm">Your business</h1>
          <label className="bz__label">Business name
            <input className="bz__input" value={name} maxLength={80} onChange={e => setName(e.target.value)}/></label>
          <label className="bz__label">City
            <input className="bz__input" value={city} maxLength={60} onChange={e => setCity(e.target.value)}/></label>
          <button className="ws-btn ws-btn--primary" disabled={busy || !name.trim()} onClick={saveDetails}>{biz ? 'Save and continue' : 'Create my business'}</button>
        </section>
      )}

      {step === 'catalog' && (
        <section className="bz__card" aria-labelledby="bz-catalog">
          <h1 id="bz-catalog" className="ws-dialog__h1 ws-dialog__h1--sm">Your catalog</h1>
          <p className="ws-muted ws-m0">Upload a CSV with the columns <code>{CSV_COLUMNS}</code>. Prices are in rupees. The floor is the lowest price your
            agent may accept; it stays private and is never shown after you save.</p>
          <label className="ws-btn"><Upload size={16} aria-hidden="true"/> Choose CSV file
            <input type="file" accept=".csv,text/csv" hidden disabled={busy} onChange={e => { onFile(e.target.files?.[0]); e.target.value = ''; }}/></label>
          <RowErrorTable rows={rowErrors}/>
          {items.length > 0 && (
            <table className="bz__table" aria-label="Your catalog">
              <thead><tr><th scope="col">Item</th><th scope="col">Category</th><th scope="col">Price</th><th scope="col">Stock</th></tr></thead>
              <tbody>{items.map(i => <tr key={i.listing_id}><td>{i.title}</td><td>{i.category}</td><td>{inr(i.price_paise)}</td><td>{i.stock}</td></tr>)}</tbody>
            </table>
          )}
          <button className="ws-btn ws-btn--primary" disabled={busy || items.length === 0} onClick={() => setStep('persona')}>Continue</button>
        </section>
      )}

      {step === 'persona' && (
        <section className="bz__card" aria-labelledby="bz-persona">
          <h1 id="bz-persona" className="ws-dialog__h1 ws-dialog__h1--sm">How should your agent sound?</h1>
          <p className="ws-muted ws-m0">Describe your style in a few sentences. This shapes tone only; it can never change your prices, floors or Scout's rules.</p>
          <label className="bz__label">Negotiation persona
            <textarea className="bz__area" value={persona} maxLength={PERSONA_MAX} onChange={e => setPersona(e.target.value)}/></label>
          <span className="ws-small ws-muted">{persona.length} / {PERSONA_MAX}</span>
          <button className="ws-btn ws-btn--primary" disabled={busy} onClick={savePersona}>Save persona</button>
        </section>
      )}

      {step === 'payout' && (
        <section className="bz__card" aria-labelledby="bz-payout">
          <h1 id="bz-payout" className="ws-dialog__h1 ws-dialog__h1--sm">Get paid</h1>
          <p className="ws-muted ws-m0">Scout pays you through Stripe. You will finish a short form on Stripe's own page (sandbox: test details are accepted).</p>
          {biz?.payout.connected && <p className="ws-note" role="status">Your payout account is created. You can reopen Stripe to finish or update it.</p>}
          <button className="ws-btn ws-btn--primary" disabled={busy} onClick={openPayout}>
            {busy ? <LoaderCircle className="ws-spin" size={16} aria-hidden="true"/> : null}
            {biz?.payout.connected ? 'Continue Stripe onboarding' : 'Connect Stripe payouts'}</button>
        </section>
      )}
    </div>
  );
}
