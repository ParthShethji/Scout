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
    billingApi.credits().then(c => { if (live) setCredits(c); }).catch(() => { if (live) setCredits(null); });
    return () => { live = false; };
  }, []);

  const buy = async () => {
    setBusy(true); setError(null);
    try {
      const {url} = await billingApi.checkout('starter');
      window.location.assign(url);
    } catch { setError('Could not open checkout. Try again.'); } finally { setBusy(false); }
  };

  return (
    <div className="ws-credits">
      {credits && (
        <span className="ws-credits__chip" aria-label={`${credits.balance} credits, ${credits.plan} plan`}>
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
