import {useEffect, useId, useRef, useState} from 'react';
import {LoaderCircle, Wallet as WalletIcon} from 'lucide-react';
import {MOCK, billingApi, inr} from './api';
import type {Wallet} from './types';
import './stripe.css';

/** Validates the typed rupee amount against the server's bounds. Returns whole paise, or an error message. */
export function parseRupees(text: string, min: number, max: number): {paise: number} | {error: string} {
  const t = text.trim().replace(/,/g, '');
  if (!/^\d+$/.test(t)) return {error: 'Enter a whole number of rupees.'};
  const paise = Number(t) * 100;
  if (paise < min || paise > max) return {error: `Enter an amount between ${inr(min)} and ${inr(max)}.`};
  return {paise};
}

/** Wallet balance and an "Add money" dialog. Money is added on Stripe's hosted Checkout (sandbox); the balance only
 *  changes once Stripe's webhook has confirmed the payment, never on the redirect back. */
export default function WalletChip() {
  const [wallet, setWallet] = useState<Wallet | null>(null);
  const [open, setOpen] = useState(false);
  const [amount, setAmount] = useState('500');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const root = useRef<HTMLDivElement>(null);
  const inputId = useId();

  useEffect(() => {
    let live = true;
    const load = () => billingApi.wallet().then(w => { if (live) setWallet(w); }).catch(() => { if (live) setWallet(null); });
    load();
    // Back from Stripe: the webhook may land a moment after the redirect, so look again a few times.
    const query = new URLSearchParams(location.hash.split('?')[1] ?? '');
    const result = query.get('topup'), session = query.get('session_id');
    const timers: number[] = [];
    if (result === 'success') {
      setNote('Payment received. Your balance updates once Stripe confirms it.');
      // Ask the server to confirm with Stripe now (works even where Stripe's webhook can't reach the server).
      if (session) billingApi.confirm(session).then(load).catch(() => undefined);
      [2000, 5000, 10000].forEach(ms => timers.push(window.setTimeout(load, ms)));
    } else if (result === 'cancelled') setNote('Top-up cancelled. Nothing was charged.');
    if (result) history.replaceState(history.state, '', location.pathname + location.search + '#/');
    return () => { live = false; timers.forEach(clearTimeout); };
  }, []);

  useEffect(() => {
    if (!open) return;
    const close = (e: MouseEvent | KeyboardEvent) => {
      if (e instanceof KeyboardEvent ? e.key === 'Escape' : !root.current?.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener('mousedown', close); document.addEventListener('keydown', close);
    return () => { document.removeEventListener('mousedown', close); document.removeEventListener('keydown', close); };
  }, [open]);

  const min = wallet?.min_topup_paise ?? 10000, max = wallet?.max_topup_paise ?? 1000000;
  const parsed = parseRupees(amount, min, max);

  const shown = error ?? ('error' in parsed ? parsed.error : null);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    if ('error' in parsed) { setError(parsed.error); return; }
    setBusy(true); setError(null);
    try {
      const {url} = await billingApi.topup(parsed.paise);
      if (MOCK && url.startsWith('#')) { setOpen(false); setBusy(false); return; } // ?mock=1: no real checkout
      const u = new URL(url, window.location.href);
      if (u.protocol !== 'https:' || u.hostname !== 'checkout.stripe.com') throw new Error('bad checkout url');
      window.location.assign(u.href);
    } catch { setError('Could not open checkout. Try again.'); setBusy(false); }
  };

  return (
    <div className="ws-wallet" ref={root}>
      {wallet && <span className="ws-wallet__chip" aria-label={'Wallet balance ' + inr(Math.max(0, wallet.balance_paise))}>
        <WalletIcon size={15} aria-hidden="true"/>{inr(Math.max(0, wallet.balance_paise))}</span>}
      <button type="button" className="ws-btn" aria-expanded={open} aria-controls="ws-topup" onClick={() => { setOpen(o => !o); setError(null); }}>
        Add money
      </button>
      {note && <span className="ws-wallet__note" role="status">{note}</span>}
      {open && (
        <form id="ws-topup" className="ws-topup" onSubmit={submit} aria-label="Add money to your wallet">
          <h2 className="ws-topup__h">Add money</h2>
          <label className="ws-topup__field" htmlFor={inputId}>Amount in rupees ({inr(min)} to {inr(max)})
            <input id={inputId} type="text" inputMode="numeric" autoComplete="off" value={amount}
                   onChange={e => { setAmount(e.target.value); setError(null); }} aria-invalid={'error' in parsed}/>
          </label>
          {shown && <span className="ws-wallet__err" role="alert">{shown}</span>}
          <div className="ws-topup__actions">
            <button type="button" className="ws-btn" onClick={() => setOpen(false)}>Cancel</button>
            <button type="submit" className="ws-btn" disabled={busy || 'error' in parsed} aria-busy={busy}>
              {busy && <LoaderCircle size={15} className="ws-spin" aria-hidden="true"/>}Continue to Stripe
            </button>
          </div>
        </form>
      )}
    </div>
  );
}
