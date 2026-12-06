// The six onboarding step cards (build plan section 1-0). Each saves through onboardingApi and shows the
// backend's own validation messages next to the field they belong to.
import {useId, useState} from 'react';
import {Check, CircleAlert, ExternalLink, LoaderCircle, Lock, RefreshCw, ShieldCheck, Wallet} from 'lucide-react';
import {inr} from './api';
import {OnboardingError, onboardingApi, rupees, splitList, usdcAmount} from './onboardingApi';
import {stepData, stepStatus, type OnboardingState, type PriceSensitivity, type StepId} from './onboardingTypes';
import type {ApprovalMode, PaymentMode} from './types';
import {MODE_HINT, MODE_LABEL, cap, relativeTime} from './workspaceUtil';

export const STEP_META: Record<StepId, {title: string; short: string; lede: string}> = {
  about_you: {title: 'About you', short: 'About you',
    lede: 'Scout uses this to plan for your household. Dietary rules are never broken: an eggless home gets eggless cakes, every time.'},
  taste: {title: 'Your taste', short: 'Taste',
    lede: 'Favourites help Scout rank options. Anything on your avoid list is left out completely.'},
  delivery: {title: 'Delivery', short: 'Delivery',
    lede: 'Connect the quick-commerce accounts Scout may fill a cart on, and the saved address to deliver to.'},
  wallet: {title: 'Agent wallet', short: 'Wallet',
    lede: "Scout pays local sellers in USDC (a digital dollar) on Hedera's test network. Your money stays in your own wallet until you approve an order."},
  guardrails: {title: 'Guardrails', short: 'Guardrails',
    lede: 'Your private spending limits and how often Scout should check with you. Sellers never see these numbers.'},
  identity: {title: 'Agent identity', short: 'Identity',
    lede: "Your buyer agent's public ID on the agent registry (ERC-8004), so sellers can check who they're dealing with."},
};

export interface StepProps {
  buyer: string; state: OnboardingState; onState: (s: OnboardingState) => void;
  onNext: () => void; onBack: (() => void) | null; index: number;
}

// ----- shared pieces --------------------------------------------------------------------------------

function Field({label, hint, error, children, id}: {label: string; hint?: React.ReactNode; error?: string; id: string; children: React.ReactNode}) {
  return (
    <div className={'ob-field' + (error ? ' ob-field--error' : '')}>
      <label htmlFor={id} className="ob-label">{label}</label>
      {hint && <span className="ob-hint" id={id + '-hint'}>{hint}</span>}
      {children}
      {error && <span className="ob-error" id={id + '-err'} role="alert"><CircleAlert size={14} aria-hidden="true"/>{error}</span>}
    </div>
  );
}
const ago = (iso: string) => { const r = relativeTime(iso, Date.now()); return /^\d+ (min|h|d)$/.test(r) ? r + ' ago' : r; };
const describe = (id: string, hint: boolean, error?: string) =>
  ({'aria-describedby': [hint ? id + '-hint' : '', error ? id + '-err' : ''].filter(Boolean).join(' ') || undefined, 'aria-invalid': error ? true : undefined});

function useSave(props: StepProps, step: StepId) {
  const [busy, setBusy] = useState<string | null>(null);
  const [err, setErr] = useState<OnboardingError | null>(null);
  const run = async (key: string, fn: () => Promise<OnboardingState>, advance = false) => {
    setBusy(key); setErr(null);
    try {
      const s = await fn(); props.onState(s);
      if (advance) props.onNext();
      return true;
    } catch (e) {
      setErr(e instanceof OnboardingError ? e : new OnboardingError((e as Error)?.message || "Can't reach Scout right now.", 0, {}, "Can't reach Scout right now. Check your connection and try again."));
      return false;
    } finally { setBusy(null); }
  };
  const skip = () => run('skip', () => onboardingApi.skip(props.buyer, step), true);
  return {busy, err, setErr, run, skip, fields: err?.fields ?? {}};
}

function Badges({step, state}: {step: StepId; state: OnboardingState}) {
  const status = stepStatus(state, step);
  const required = step === 'wallet' || step === 'guardrails';
  return (
    <div className="ob-badges">
      {required && <span className="ws-badge ws-badge--held"><Lock size={12} aria-hidden="true"/> Required before paying</span>}
      {!required && <span className="ws-badge ws-badge--neutral">Optional</span>}
      {status === 'complete' && <span className="ws-badge ws-badge--ok"><Check size={12} aria-hidden="true"/> Saved</span>}
      {status === 'skipped' && <span className="ws-badge ws-badge--neutral">Skipped for now</span>}
    </div>
  );
}

function StepFrame({step, props, err, children, footer}: {
  step: StepId; props: StepProps; err: OnboardingError | null; children: React.ReactNode; footer: React.ReactNode;
}) {
  const meta = STEP_META[step];
  return (
    <section className="ob-card" aria-labelledby="ob-step-h">
      <div className="ob-card__head">
        <div className="ws-eyebrow">STEP {props.index + 1} OF 6</div>
        <h1 id="ob-step-h" tabIndex={-1} className="ob-card__title">{meta.title}</h1>
        <p className="ob-lede">{meta.lede}</p>
        <Badges step={step} state={props.state}/>
      </div>
      <div className="ob-card__body">{children}</div>
      {err && (err.form || Object.keys(err.fields).length === 0) && (
        <p className="ws-note ws-note--refused ob-formerr" role="alert"><CircleAlert size={16} aria-hidden="true"/>{err.form ?? err.message}</p>
      )}
      <div className="ob-card__foot">{footer}</div>
    </section>
  );
}

/** Back · Skip for now · Save & continue. A saved step offers "Continue" instead of "Skip". Steps whose saving
 * happens inline (delivery, wallet, identity) pass ``inline``: their footer only moves between steps. */
function Footer({props, step, busy, skip, inline}: {props: StepProps; step: StepId; busy: string | null; skip: () => void; inline?: boolean}) {
  const done = stepStatus(props.state, step) === 'complete';
  const required = step === 'wallet' || step === 'guardrails';
  return (
    <>
      {props.onBack ? <button type="button" className="ws-btn" onClick={props.onBack} disabled={!!busy}>Back</button> : <span/>}
      <div className="ob-foot__right">
        {!done && (
          <button type="button" className="ws-btn" onClick={skip} disabled={!!busy} aria-busy={busy === 'skip'}
            aria-describedby={required ? 'ob-skip-note' : undefined}>
            {busy === 'skip' ? 'Skipping…' : 'Skip for now'}
          </button>
        )}
        {done && !inline && <button type="button" className="ws-btn" onClick={props.onNext} disabled={!!busy}>Continue without changes</button>}
        {done && inline && <button type="button" className="ws-btn ws-btn--primary" onClick={props.onNext} disabled={!!busy}>Continue</button>}
        {!inline && (
          <button type="submit" className="ws-btn ws-btn--primary" disabled={!!busy} aria-busy={busy === 'save'}>
            {busy === 'save' && <LoaderCircle size={16} className="ws-spin" aria-hidden="true"/>}{busy === 'save' ? 'Saving…' : 'Save & continue'}
          </button>
        )}
      </div>
      {required && !done && <p id="ob-skip-note" className="ob-skipnote">You can skip this for now, but Scout can't pay for a cake until it's done.</p>}
    </>
  );
}

function ListInput({id, value, onChange, placeholder, error, hint}: {
  id: string; value: string; onChange: (v: string) => void; placeholder: string; error?: string; hint?: boolean;
}) {
  return <input id={id} className="ob-input" value={value} onChange={e => onChange(e.target.value)} placeholder={placeholder}
    autoComplete="off" {...describe(id, !!hint, error)}/>;
}

// ----- 1 · About you ---------------------------------------------------------------------------------

export function AboutYouStep(props: StepProps) {
  const saved = stepData(props.state, 'about_you');
  const fromProfile = props.state.hard_constraints.dietary; // e.g. a rule confirmed after a task
  const [name, setName] = useState(saved?.name ?? '');
  const [city, setCity] = useState(saved?.city ?? '');
  const [veg, setVeg] = useState(saved?.dietary.vegetarian ?? fromProfile.includes('vegetarian'));
  const [eggless, setEggless] = useState(saved?.dietary.eggless ?? fromProfile.includes('eggless'));
  const [allergies, setAllergies] = useState((saved?.dietary.allergies ?? []).join(', '));
  const [household, setHousehold] = useState(String(saved?.household_size ?? 1));
  const {busy, err, run, skip, fields} = useSave(props, 'about_you');
  const id = useId();
  const submit = (e: React.FormEvent) => {
    e.preventDefault();
    const size = Number(household);
    run('save', () => onboardingApi.save(props.buyer, 'about_you', {
      name: name.trim(), city: city.trim(), household_size: Number.isInteger(size) ? size : household,
      dietary: {vegetarian: veg, eggless, allergies: splitList(allergies)},
    }), true);
  };
  return (
    <form onSubmit={submit} noValidate>
      <StepFrame step="about_you" props={props} err={err} footer={<Footer props={props} step="about_you" busy={busy} skip={skip}/>}>
        <div className="ob-grid">
          <Field id={id + 'n'} label="Your name" error={fields.name}>
            <input id={id + 'n'} className="ob-input" value={name} onChange={e => setName(e.target.value)} autoComplete="given-name" {...describe(id + 'n', false, fields.name)}/>
          </Field>
          <Field id={id + 'c'} label="City" hint="Where most deliveries go." error={fields.city}>
            <input id={id + 'c'} className="ob-input" value={city} onChange={e => setCity(e.target.value)} list={id + 'cities'} autoComplete="address-level2" {...describe(id + 'c', true, fields.city)}/>
            <datalist id={id + 'cities'}><option value="Bengaluru"/><option value="Mumbai"/><option value="Delhi"/></datalist>
          </Field>
        </div>
        <fieldset className="ob-fieldset">
          <legend className="ob-label">Food rules for your home</legend>
          <span className="ob-hint">Scout treats these as rules, not preferences.</span>
          <div className="ob-checks">
            <label className="ob-check"><input type="checkbox" checked={eggless} onChange={e => setEggless(e.target.checked)}/><span><strong>Eggless</strong><small>Every cake and bake without egg</small></span></label>
            <label className="ob-check"><input type="checkbox" checked={veg} onChange={e => setVeg(e.target.checked)}/><span><strong>Vegetarian</strong><small>No meat or fish in any food</small></span></label>
          </div>
          {fields.dietary && !fields['dietary.allergies'] && <span className="ob-error" role="alert"><CircleAlert size={14} aria-hidden="true"/>{fields.dietary}</span>}
        </fieldset>
        <div className="ob-grid">
          <Field id={id + 'a'} label="Allergies" hint="Separate with commas, e.g. peanut, sesame." error={fields['dietary.allergies'] ?? Object.entries(fields).find(([k]) => k.startsWith('dietary.allergies.'))?.[1]}>
            <ListInput id={id + 'a'} value={allergies} onChange={setAllergies} placeholder="None" hint error={fields['dietary.allergies']}/>
          </Field>
          <Field id={id + 'h'} label="People at home" error={fields.household_size}>
            <input id={id + 'h'} className="ob-input ob-input--short" type="number" min={1} max={20} step={1} inputMode="numeric" value={household}
              onChange={e => setHousehold(e.target.value)} {...describe(id + 'h', false, fields.household_size)}/>
          </Field>
        </div>
      </StepFrame>
    </form>
  );
}

// ----- 2 · Taste -------------------------------------------------------------------------------------

const FLAVOURS = ['chocolate', 'vanilla', 'red velvet', 'butterscotch', 'pineapple', 'black forest'];
const SENSITIVITY: {value: PriceSensitivity; label: string; hint: string}[] = [
  {value: 'value', label: 'Best value', hint: 'Lean towards the lowest fair price.'},
  {value: 'balanced', label: 'Balanced', hint: 'Weigh price, quality and reviews evenly.'},
  {value: 'premium', label: 'Premium', hint: 'Favour well-reviewed sellers, even if pricier.'},
];

export function TasteStep(props: StepProps) {
  const saved = stepData(props.state, 'taste');
  const [flavours, setFlavours] = useState<string[]>(saved?.favourite_flavours ?? []);
  const [stores, setStores] = useState((saved?.preferred_stores ?? []).join(', '));
  const [brands, setBrands] = useState((saved?.preferred_brands ?? []).join(', '));
  const [avoid, setAvoid] = useState((saved?.avoid_items ?? []).join(', '));
  const [price, setPrice] = useState<PriceSensitivity>(saved?.price_sensitivity ?? 'balanced');
  const {busy, err, run, skip, fields} = useSave(props, 'taste');
  const id = useId();
  const toggle = (f: string) => setFlavours(cur => cur.includes(f) ? cur.filter(x => x !== f) : [...cur, f]);
  const submit = (e: React.FormEvent) => {
    e.preventDefault();
    run('save', () => onboardingApi.save(props.buyer, 'taste', {
      favourite_flavours: flavours, preferred_stores: splitList(stores), preferred_brands: splitList(brands),
      avoid_items: splitList(avoid), price_sensitivity: price,
    }), true);
  };
  return (
    <form onSubmit={submit} noValidate>
      <StepFrame step="taste" props={props} err={err} footer={<Footer props={props} step="taste" busy={busy} skip={skip}/>}>
        <fieldset className="ob-fieldset">
          <legend className="ob-label">Favourite flavours</legend>
          <span className="ob-hint">Scout uses these to personalise cakes, snacks and treats. The first one is your default when a request doesn't say.</span>
          <div className="ob-toggles">
            {FLAVOURS.map(f => {
              const n = flavours.indexOf(f);
              return (
                <button type="button" key={f} className="ob-toggle" aria-pressed={n >= 0} onClick={() => toggle(f)}>
                  {n === 0 ? <Check size={14} aria-hidden="true"/> : null}{cap(f)}{n === 0 && <span className="ob-toggle__tag">default</span>}
                </button>
              );
            })}
          </div>
          {fields.favourite_flavours && <span className="ob-error" role="alert"><CircleAlert size={14} aria-hidden="true"/>{fields.favourite_flavours}</span>}
        </fieldset>
        <div className="ob-grid">
          <Field id={id + 's'} label="Stores you like" hint="Separate with commas." error={fields.preferred_stores}>
            <ListInput id={id + 's'} value={stores} onChange={setStores} placeholder="e.g. Theobroma" hint error={fields.preferred_stores}/>
          </Field>
          <Field id={id + 'b'} label="Brands you like" hint="Separate with commas." error={fields.preferred_brands}>
            <ListInput id={id + 'b'} value={brands} onChange={setBrands} placeholder="e.g. Amul" hint error={fields.preferred_brands}/>
          </Field>
        </div>
        <Field id={id + 'v'} label="Never buy" hint="Scout leaves these out completely, e.g. fondant, cola." error={fields.avoid_items}>
          <ListInput id={id + 'v'} value={avoid} onChange={setAvoid} placeholder="Nothing" hint error={fields.avoid_items}/>
        </Field>
        <fieldset className="ob-fieldset">
          <legend className="ob-label">When comparing prices</legend>
          <div className="ob-options" role="radiogroup">
            {SENSITIVITY.map(o => (
              <label key={o.value} className="ob-option">
                <input type="radio" name={id + 'p'} value={o.value} checked={price === o.value} onChange={() => setPrice(o.value)}/>
                <span><strong>{o.label}</strong><small>{o.hint}</small></span>
              </label>
            ))}
          </div>
        </fieldset>
      </StepFrame>
    </form>
  );
}

// ----- 3 · Delivery ----------------------------------------------------------------------------------

const PROVIDER_STATE: Record<string, string> = {
  not_linked: 'Not linked', disconnected: 'Not connected', connected_unreviewed: 'Connected', reviewed: 'Connected',
};

export function DeliveryStep(props: StepProps) {
  const {delivery} = props.state;
  const [code, setCode] = useState('');
  const {busy, err, run, skip, fields} = useSave(props, 'delivery');
  const id = useId();
  const link = (e: React.FormEvent) => {
    e.preventDefault();
    run('link', () => onboardingApi.linkBasket(props.buyer, code)).then(okd => { if (okd) setCode(''); });
  };
  const rows: {key: 'zepto' | 'instamart'; name: string; optional: boolean}[] = [
    {key: 'zepto', name: 'Zepto', optional: false}, {key: 'instamart', name: 'Swiggy Instamart', optional: true},
  ];
  return (
    <StepFrame step="delivery" props={props} err={err}
      footer={<Footer props={props} step="delivery" busy={busy} skip={skip} inline/>}>
      {!delivery.linked ? (
        <form className="ob-panel" onSubmit={link} noValidate>
          <h2 className="ob-panel__h">Link your basket account</h2>
          <p className="ob-hint">Connect Zepto (and Instamart, if you like) in the <a href="?view=basket">basket view</a> first, and choose a saved address there. Then paste the basket access code here. Scout uses it once to link the accounts and doesn't keep it.</p>
          <div className="ob-inline">
            <Field id={id + 'k'} label="Basket access code" error={fields.authorization}>
              <input id={id + 'k'} className="ob-input" type="password" autoComplete="off" value={code} onChange={e => setCode(e.target.value)}/>
            </Field>
            <button type="submit" className="ws-btn ws-btn--primary" disabled={!!busy || !code.trim()} aria-busy={busy === 'link'}>
              {busy === 'link' && <LoaderCircle size={16} className="ws-spin" aria-hidden="true"/>}Link basket
            </button>
          </div>
        </form>
      ) : (
        <ul className="ob-providers">
          {rows.map(r => {
            const p = delivery.providers[r.key];
            const current = p.address_ref_current;
            return (
              <li key={r.key} className="ob-provider">
                <div className="ws-stack-2">
                  <strong>{r.name}{r.optional && <span className="ws-muted ws-tiny"> · optional</span>}</strong>
                  <span className="ws-small ws-muted">
                    {PROVIDER_STATE[p.state] ?? cap(p.state.replaceAll('_', ' '))}
                    {p.connected && (current ? ' · delivering to your saved address' : p.address_selected ? ' · saved address ready' : ' · choose an address in the basket view')}
                  </span>
                </div>
                {current ? <span className="ws-badge ws-badge--ok"><Check size={12} aria-hidden="true"/> In use</span>
                  : p.connected && p.address_selected ? (
                    <button type="button" className="ws-btn" disabled={!!busy} aria-busy={busy === 'use:' + r.key}
                      onClick={() => run('use:' + r.key, () => onboardingApi.useSavedAddress(props.buyer, [r.key]))}>
                      {busy === 'use:' + r.key && <LoaderCircle size={16} className="ws-spin" aria-hidden="true"/>}Use this address
                    </button>
                  ) : <a className="ws-link" href="?view=basket">Open basket view</a>}
              </li>
            );
          })}
        </ul>
      )}
      <p className="ob-fine"><Lock size={13} aria-hidden="true"/> Scout stores only a reference to the address you chose, never the address itself.</p>
    </StepFrame>
  );
}

// ----- 4 · Wallet ------------------------------------------------------------------------------------

const PAY_MISSING: Record<string, string> = {
  wallet: 'Add your Hedera testnet account below.',
  'wallet.not_found': "We couldn't find that account on Hedera's test network. Check the ID.",
  'wallet.unverified': "We couldn't reach Hedera just now. Press Refresh in a moment.",
  'wallet.spender_id': 'The allowance must be for Scout’s payment contract.',
  'wallet.usdc_association': 'Turn on USDC for this account in your wallet app (it’s called “associating” the token).',
  'wallet.usdc_allowance_units': 'Give Scout’s payment contract an allowance in your wallet app, then press Refresh.',
  guardrails: 'Set your guardrails in the next step.',
};

function WalletStatus({state, busy, onRefresh}: {state: OnboardingState; busy: string | null; onRefresh: () => void}) {
  const w = stepData(state, 'wallet');
  if (!w) return null;
  const tone = w.status === 'verified' ? 'ok' : w.status === 'not_found' ? 'refused' : 'held';
  const title = {verified: 'Agent wallet connected', not_found: 'Account not found', unverified: "Couldn't check right now"}[w.status];
  const short = (a: string) => a.slice(0, 6) + '…' + a.slice(-4);
  const missing = state.missing_for_payment.filter(m => m.startsWith('wallet'));
  return (
    <div className={'ob-observed ob-observed--' + tone} aria-live="polite">
      <div className="ws-spread ws-center">
        <strong className="ob-observed__title">{w.status === 'verified' ? <ShieldCheck size={16} aria-hidden="true"/> : <CircleAlert size={16} aria-hidden="true"/>}{title}</strong>
        <button type="button" className="ws-btn ob-btn--sm" onClick={onRefresh} disabled={!!busy} aria-busy={busy === 'refresh'}>
          <RefreshCw size={14} aria-hidden="true" className={busy === 'refresh' ? 'ws-spin' : undefined}/>Refresh
        </button>
      </div>
      {w.status === 'verified' && (
        <div className="ob-wallet">
          <span className="ob-wallet__icon" aria-hidden="true"><Wallet size={18}/></span>
          <div className="ob-wallet__id">
            <span className="ob-wallet__addr" title={w.evm_address ?? undefined}>{w.evm_address ? short(w.evm_address) : w.hedera_account_id}</span>
            <span className="ob-wallet__sub">{w.hedera_account_id} · Hedera testnet</span>
          </div>
          <span className="ob-wallet__pill"><span className="ob-wallet__dot" aria-hidden="true"/>Connected</span>
        </div>
      )}
      <dl className="ob-facts">
        {w.status !== 'verified' && <div><dt>Account</dt><dd>{w.hedera_account_id}</dd></div>}
        {w.status === 'verified' && <>
          <div><dt>Accepts USDC</dt><dd>{w.usdc_associated ? 'Yes' : 'Not yet'}</dd></div>
          <div><dt>USDC balance</dt><dd>{usdcAmount(w.usdc_balance_units)}</dd></div>
          <div><dt>Allowance for Scout</dt><dd className={w.usdc_allowance_units ? 'ob-strong' : ''}>{usdcAmount(w.usdc_allowance_units)}</dd></div>
        </>}
        <div><dt>Checked</dt><dd><time dateTime={w.observed_at}>{ago(w.observed_at)}</time> · read from the public Hedera record</dd></div>
      </dl>
      {missing.length > 0 && <ul className="ob-todo">{missing.map(m => <li key={m}>{PAY_MISSING[m] ?? m}</li>)}</ul>}
      {state.links?.wallet_account && (
        <a className="ws-link" href={state.links.wallet_account} target="_blank" rel="noreferrer">
          View on HashScan <ExternalLink size={13} aria-hidden="true"/><span className="ws-sr"> (opens in a new tab)</span>
        </a>
      )}
    </div>
  );
}

export function WalletStep(props: StepProps) {
  const saved = stepData(props.state, 'wallet');
  const [account, setAccount] = useState(saved?.hedera_account_id ?? '');
  const [changing, setChanging] = useState(false);
  const connected = saved?.status === 'verified' && !changing;
  const {busy, err, run, skip, fields} = useSave(props, 'wallet');
  const id = useId();
  const check = (e: React.FormEvent) => {
    e.preventDefault();
    run('check', () => onboardingApi.save(props.buyer, 'wallet', {hedera_account_id: account.trim()}))
      .then(() => setChanging(false));
  };
  return (
    <StepFrame step="wallet" props={props} err={err}
      footer={<Footer props={props} step="wallet" busy={busy} skip={skip} inline/>}>
      {!connected && <><form className="ob-inline" onSubmit={check} noValidate>
        <Field id={id + 'w'} label="Hedera testnet account ID" hint="Looks like 0.0.12345. You'll find it in your wallet app (e.g. HashPack)." error={fields.hedera_account_id}>
          <input id={id + 'w'} className="ob-input" value={account} onChange={e => setAccount(e.target.value)} placeholder="0.0.12345"
            inputMode="decimal" autoComplete="off" spellCheck={false} {...describe(id + 'w', true, fields.hedera_account_id)}/>
        </Field>
        <button type="submit" className="ws-btn ws-btn--primary" disabled={!!busy || !account.trim()} aria-busy={busy === 'check'}>
          {busy === 'check' && <LoaderCircle size={16} className="ws-spin" aria-hidden="true"/>}{busy === 'check' ? 'Checking…' : saved ? 'Save & check again' : 'Save & check'}
        </button>
      </form>
      <p className="ob-fine"><Lock size={13} aria-hidden="true"/> Scout only needs your account ID. It will never ask for your private key or recovery phrase, so never paste them anywhere in Scout.</p></>}
      <WalletStatus state={props.state} busy={busy} onRefresh={() => run('refresh', () => onboardingApi.refreshWallet(props.buyer))}/>
      {connected && <button type="button" className="ws-link ob-wallet__change" onClick={() => setChanging(true)}>Change wallet</button>}
      <details className="ob-explain">
        <summary>What's an allowance?</summary>
        <p>An allowance is a spending limit you set from your own wallet. Scout's payment contract{props.state.links?.payment_collector
          ? <> (<a href={props.state.links.payment_collector} target="_blank" rel="noreferrer">0.0.11711193<span className="ws-sr"> (opens in a new tab)</span></a>)</> : ''} can collect
          up to that amount, and only for an order you've approved. Payments are held in escrow until you confirm delivery. Lower or remove it any time in your wallet.</p>
      </details>
    </StepFrame>
  );
}

// ----- 5 · Guardrails --------------------------------------------------------------------------------

const MODES: ApprovalMode[] = ['approve_each', 'approve_final', 'trusted_within_limits'];
const toPaise = (v: string) => { const n = Number(v.replace(/[,\s₹]/g, '')); return Number.isFinite(n) && v.trim() ? Math.round(n * 100) : NaN; };

export function GuardrailsStep(props: StepProps) {
  const saved = stepData(props.state, 'guardrails');
  const [budget, setBudget] = useState(rupees(saved?.party_budget_paise));
  const [capItem, setCapItem] = useState(rupees(saved?.per_item_cap_paise));
  const [mode, setMode] = useState<ApprovalMode>(saved?.approval_mode ?? 'approve_final');
  const [pay, setPay] = useState<PaymentMode>(saved?.payment_mode ?? 'test');
  const {busy, err, setErr, run, skip, fields} = useSave(props, 'guardrails');
  const id = useId();
  const submit = (e: React.FormEvent) => {
    e.preventDefault();
    const b = toPaise(budget), c = toPaise(capItem);
    const local: Record<string, string> = {};
    if (Number.isNaN(b)) local.party_budget_paise = 'Enter an amount in rupees.';
    if (Number.isNaN(c)) local.per_item_cap_paise = 'Enter an amount in rupees.';
    if (Object.keys(local).length) { setErr(new OnboardingError('Some answers need another look.', 422, local)); return; }
    run('save', () => onboardingApi.save(props.buyer, 'guardrails',
      {party_budget_paise: b, per_item_cap_paise: c, approval_mode: mode, payment_mode: pay}), true);
  };
  return (
    <form onSubmit={submit} noValidate>
      <StepFrame step="guardrails" props={props} err={err} footer={<Footer props={props} step="guardrails" busy={busy} skip={skip}/>}>
        <div className="ob-grid">
          <Field id={id + 'b'} label="Default party budget" hint="Used when a request doesn't name one." error={fields.party_budget_paise}>
            <span className="ob-money"><span aria-hidden="true">₹</span>
              <input id={id + 'b'} className="ob-input" inputMode="numeric" value={budget} onChange={e => setBudget(e.target.value)} placeholder="6000" {...describe(id + 'b', true, fields.party_budget_paise)}/>
            </span>
          </Field>
          <Field id={id + 'c'} label="Most for any one item" hint="Scout won't agree a single deal above this." error={fields.per_item_cap_paise}>
            <span className="ob-money"><span aria-hidden="true">₹</span>
              <input id={id + 'c'} className="ob-input" inputMode="numeric" value={capItem} onChange={e => setCapItem(e.target.value)} placeholder="3000" {...describe(id + 'c', true, fields.per_item_cap_paise)}/>
            </span>
          </Field>
        </div>
        <fieldset className="ob-fieldset">
          <legend className="ob-label">How Scout asks you</legend>
          <span className="ob-hint">You can change this on any task.</span>
          <div className="ob-options" role="radiogroup">
            {MODES.map(m => (
              <label key={m} className="ob-option">
                <input type="radio" name={id + 'm'} value={m} checked={mode === m} onChange={() => setMode(m)}/>
                <span><strong>{MODE_LABEL[m]}</strong><small>{MODE_HINT[m]}</small></span>
              </label>
            ))}
          </div>
        </fieldset>
        <fieldset className="ob-fieldset">
          <legend className="ob-label">Payments</legend>
          <div className="ob-options ob-options--two" role="radiogroup">
            <label className="ob-option">
              <input type="radio" name={id + 'pm'} checked={pay === 'test'} onChange={() => setPay('test')}/>
              <span><strong>Test mode</strong><small>Nothing is charged. Orders stop at a test receipt.</small></span>
            </label>
            <label className="ob-option">
              <input type="radio" name={id + 'pm'} checked={pay === 'real'} onChange={() => setPay('real')}/>
              <span><strong>Real payments</strong><small>Your default only. Scout still asks you to approve real payments on each task.</small></span>
            </label>
          </div>
        </fieldset>
        {saved && <p className="ob-fine"><Lock size={13} aria-hidden="true"/> Currently {inr(saved.party_budget_paise)} per party, up to {inr(saved.per_item_cap_paise)} per item. Private to you.</p>}
      </StepFrame>
    </form>
  );
}

// ----- 6 · Identity ----------------------------------------------------------------------------------

const ID_REASONS: Record<string, string> = {
  live_hedera_disabled: "Live checks are switched off on this server, so Scout saved your ID but couldn't confirm it yet.",
  verifier_failed: "Couldn't reach the agent registry. Press Refresh in a moment.",
};

export function IdentityStep(props: StepProps) {
  const saved = stepData(props.state, 'identity');
  const [agent, setAgent] = useState(saved?.erc8004_agent_id ?? '');
  const {busy, err, run, skip, fields} = useSave(props, 'identity');
  const id = useId();
  const check = (key: string, value: string) => run(key, () => onboardingApi.save(props.buyer, 'identity', {erc8004_agent_id: value}));
  const tone = saved?.status === 'verified' ? 'ok' : saved?.status === 'rejected' ? 'refused' : 'held';
  return (
    <StepFrame step="identity" props={props} err={err}
      footer={<Footer props={props} step="identity" busy={busy} skip={skip} inline/>}>
      <form className="ob-inline" onSubmit={e => { e.preventDefault(); check('check', agent.trim()); }} noValidate>
        <Field id={id + 'i'} label="Buyer agent ID" hint="The number your agent got when it was registered, e.g. 205." error={fields.erc8004_agent_id}>
          <input id={id + 'i'} className="ob-input ob-input--short" inputMode="numeric" value={agent} onChange={e => setAgent(e.target.value)} placeholder="205"
            autoComplete="off" {...describe(id + 'i', true, fields.erc8004_agent_id)}/>
        </Field>
        <button type="submit" className="ws-btn ws-btn--primary" disabled={!!busy || !agent.trim()} aria-busy={busy === 'check'}>
          {busy === 'check' && <LoaderCircle size={16} className="ws-spin" aria-hidden="true"/>}{busy === 'check' ? 'Checking…' : 'Save & verify'}
        </button>
      </form>
      {saved && (
        <div className={'ob-observed ob-observed--' + tone} aria-live="polite">
          <div className="ws-spread ws-center">
            <strong className="ob-observed__title">
              {saved.verified ? <ShieldCheck size={16} aria-hidden="true"/> : <CircleAlert size={16} aria-hidden="true"/>}
              {saved.verified ? 'Verified on the agent registry' : saved.status === 'rejected' ? "This ID didn't pass the check" : 'Saved, not verified yet'}
            </strong>
            <button type="button" className="ws-btn ob-btn--sm" disabled={!!busy} aria-busy={busy === 'refresh'} onClick={() => check('refresh', saved.erc8004_agent_id)}>
              <RefreshCw size={14} aria-hidden="true" className={busy === 'refresh' ? 'ws-spin' : undefined}/>Refresh
            </button>
          </div>
          <dl className="ob-facts">
            <div><dt>Agent</dt><dd>#{saved.erc8004_agent_id}</dd></div>
            <div><dt>Checked</dt><dd><time dateTime={saved.observed_at}>{ago(saved.observed_at)}</time></dd></div>
          </dl>
          {(saved.reasons.length > 0 || saved.warnings.length > 0) && (
            <ul className="ob-todo">{[...saved.reasons, ...saved.warnings].map(r => <li key={r}>{ID_REASONS[r] ?? r}</li>)}</ul>
          )}
          {props.state.links?.identity_registry && (
            <a className="ws-link" href={props.state.links.identity_registry} target="_blank" rel="noreferrer">
              View the registry on HashScan <ExternalLink size={13} aria-hidden="true"/><span className="ws-sr"> (opens in a new tab)</span>
            </a>
          )}
        </div>
      )}
    </StepFrame>
  );
}

export const STEP_COMPONENTS: Record<StepId, (p: StepProps) => React.ReactElement> = {
  about_you: AboutYouStep, taste: TasteStep, delivery: DeliveryStep, wallet: WalletStep, guardrails: GuardrailsStep, identity: IdentityStep,
};
