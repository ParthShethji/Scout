import {useEffect, useState} from 'react';
import {Coins, LoaderCircle} from 'lucide-react';
import {billingApi} from './api';
import type {Credits} from './types';
import './stripe.css';

/** Credit balance and a "Buy credits" action. Checkout happens on Stripe's hosted page (sandbox). */
export default function CreditsChip() {
  const [credits, setCredits] = useState<Credits | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let live = true;
    const load = () => billingApi.credits().then(c => { if (live) setCredits(c); }).catch(() => { if (live) setCredits(null); });
    load();
    // Back from Stripe Checkout (/billing?checkout=success&session_id=...): confirm with Stripe, then reload.
    const query = new URLSearchParams(location.search);
    const session = query.get('checkout') === 'success' ? query.get('session_id') : null;
    if (session) billingApi.confirm(session).then(load).catch(() => undefined);
    if (query.get('checkout')) history.replaceState(history.state, '', '/' + location.hash);
    return () => { live = false; };
  }, []);

  const buy = async () => {
    setBusy(true); setError(null);
    try {
      const {url} = await billingApi.checkout('starter');
      const u = new URL(url, window.location.href);
      if (u.protocol !== 'https:' || u.hostname !== 'checkout.stripe.com') throw new Error('bad checkout url');
      window.location.assign(u.href);
    } catch { setError('Could not open checkout. Try again.'); } finally { setBusy(false); }
  };

  return (
    <div className="ws-credits">
      {credits && (
        <span className="ws-credits__chip">
          <Coins size={15} aria-hidden="true"/>{credits.balance} credits
          <span className="ws-credits__plan">{credits.plan}</span>
        </span>
      )}
      <button type="button" className="ws-btn" onClick={buy} disabled={busy} aria-busy={busy}>
        {busy && <LoaderCircle size={15} className="ws-spin" aria-hidden="true"/>}Buy credits
      </button>
      {error && <span className="ws-credits__err" role="alert">{error}</span>}
    </div>
  );
}
