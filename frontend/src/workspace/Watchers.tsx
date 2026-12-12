import {useEffect, useState, type FormEvent} from 'react';
import {Eye, LoaderCircle} from 'lucide-react';
import {inr, watchesApi} from './api';
import type {Provider, Watch} from './types';
import './stripe.css';

const PROVIDERS: {value: Provider; label: string}[] = [
  {value: 'zepto', label: 'Zepto'}, {value: 'instamart', label: 'Instamart'}, {value: 'shopify', label: 'Shopify stores'},
];
const providerLabel = (p: Provider) => PROVIDERS.find(x => x.value === p)?.label ?? 'Scout sellers';
const STATUS: Record<Watch['status'], {label: string; cls: string}> = {
  watching: {label: 'Watching', cls: 'ws-badge--neutral'}, paused_no_credits: {label: 'Paused: out of credits', cls: 'ws-badge--held'}, hit_pending: {label: 'Target hit: setting up', cls: 'ws-badge--neutral'}, hit: {label: 'Target hit', cls: 'ws-badge--ok'}, error: {label: 'Could not set up', cls: 'ws-badge--held'}, stopped: {label: 'Stopped', cls: 'ws-badge--held'},
};
const checked = (iso: string) => new Date(iso).toLocaleString('en-IN', {day: 'numeric', month: 'short', hour: 'numeric', minute: '2-digit'});

/** Price and restock watchers. Each one meters an alert when it fires. */
export default function Watchers() {
  const [watches, setWatches] = useState<Watch[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [phrase, setPhrase] = useState('');
  const [provider, setProvider] = useState<Provider>('zepto');
  const [target, setTarget] = useState('');
  const [restock, setRestock] = useState(false);

  useEffect(() => {
    let live = true;
    watchesApi.list().then(w => { if (live) setWatches(w); }).catch(() => { if (live) { setWatches([]); setError('Could not load your watchers.'); } });
    return () => { live = false; };
  }, []);

  const targetPaise = target.trim() === '' ? undefined : Math.round(Number(target) * 100);
  const valid = phrase.trim().length > 0 && (restock || (targetPaise != null && targetPaise > 0));

  const add = async (e: FormEvent) => {
    e.preventDefault();
    if (!valid || busy) return;
    setBusy('add'); setError(null);
    try {
      const w = await watchesApi.create({phrase: phrase.trim(), provider, restock, ...(targetPaise ? {target_price_paise: targetPaise} : {})});
      setWatches(list => [w, ...(list ?? [])]);
      setPhrase(''); setTarget(''); setRestock(false);
    } catch { setError('Could not add that watcher. Try again.'); } finally { setBusy(null); }
  };
  const stop = async (id: string) => {
    setBusy('rm:' + id); setError(null);
    try { await watchesApi.remove(id); setWatches(list => (list ?? []).filter(w => w.watch_id !== id)); }
    catch { setError('Could not stop that watcher. Try again.'); } finally { setBusy(null); }
  };

  return (
    <section className="ws-card ws-watch" aria-labelledby="ws-watch-h">
      <h2 id="ws-watch-h"><Eye size={18} aria-hidden="true"/> Watchers <span className="ws-group__sub">Scout checks prices and stock for you</span></h2>
      <form className="ws-watch__form" onSubmit={add}>
        <label className="ws-watch__field">What to watch
          <input type="text" value={phrase} onChange={e => setPhrase(e.target.value)} placeholder="e.g. Amul butter 500 g" required/>
        </label>
        <label className="ws-watch__field">Where
          <select value={provider} onChange={e => setProvider(e.target.value as Provider)}>
            {PROVIDERS.map(p => <option key={p.value} value={p.value}>{p.label}</option>)}
          </select>
        </label>
        <label className="ws-watch__field">Alert at or below (₹)
          <input type="number" min="1" step="1" inputMode="numeric" value={target} onChange={e => setTarget(e.target.value)} placeholder="optional"/>
        </label>
        <label className="ws-watch__check"><input type="checkbox" checked={restock} onChange={e => setRestock(e.target.checked)}/>Tell me on restock</label>
        <button type="submit" className="ws-btn ws-btn--primary" disabled={!valid || busy === 'add'} aria-busy={busy === 'add'}>
          {busy === 'add' && <LoaderCircle size={15} className="ws-spin" aria-hidden="true"/>}Add watcher
        </button>
      </form>
      {error && <p className="ws-note ws-note--refused" role="alert">{error}</p>}
      {watches === null ? <p className="ws-muted ws-small" aria-busy="true">Loading watchers…</p>
        : watches.length === 0 ? <p className="ws-muted ws-small">No watchers yet. Add one and Scout will tell you when the price or stock changes.</p> : (
          <ul className="ws-watch__list" aria-label="Your watchers">
            {watches.map(w => (
              <li key={w.watch_id} className="ws-watch__row">
                <div className="ws-watch__what">
                  <strong>{w.phrase}</strong>
                  <span className="ws-muted">
                    {providerLabel(w.provider)}
                    {w.target_price_paise != null && <> · at or below {inr(w.target_price_paise)}</>}
                    {w.restock && <> · restock</>}
                    {' · last checked '}{checked(w.last_checked_at)}
                  </span>
                </div>
                <span className={'ws-badge ' + STATUS[w.status].cls}>{STATUS[w.status].label}</span>
                {w.status !== 'stopped' && w.status !== 'error' && (
                  <button type="button" className="ws-btn" onClick={() => stop(w.watch_id)} disabled={!!busy} aria-busy={busy === 'rm:' + w.watch_id}
                    aria-label={`Stop watching ${w.phrase}`}>Stop</button>
                )}
              </li>
            ))}
          </ul>
        )}
    </section>
  );
}
