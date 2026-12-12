// The onboarding step cards (build plan section 1-0). Each saves through onboardingApi and shows the
// backend's own validation messages next to the field they belong to.
import {useEffect, useId, useRef, useState} from 'react';
import {Check, CircleAlert, CreditCard, LoaderCircle, Lock} from 'lucide-react';
import {inr} from './api';
import {OnboardingError, onboardingApi, rupees, splitList} from './onboardingApi';
import {STEP_IDS, stepData, stepStatus, type OnboardingState, type PriceSensitivity, type StepId} from './onboardingTypes';
import type {ApprovalMode, PaymentMode} from './types';
import {MODE_HINT, MODE_LABEL, cap, relativeTime} from './workspaceUtil';

export const STEP_META: Record<StepId, {title: string; short: string; lede: string}> = {
  about_you: {title: 'About you', short: 'About you',
    lede: 'Scout uses this to plan for your household. Dietary rules are never broken: an eggless home gets eggless cakes, every time.'},
  taste: {title: 'Your taste', short: 'Taste',
    lede: 'Favourites help Scout rank options. Anything on your avoid list is left out completely.'},
  delivery: {title: 'Stores', short: 'Stores',
    lede: 'Connect each store once: Scout reuses it on every task and only asks again if a store signs you out.'},
  guardrails: {title: 'Guardrails', short: 'Guardrails',
    lede: 'Your private spending limits and how often Scout should check with you. Sellers never see these numbers.'},
  payment: {title: 'Payment', short: 'Payment',
    lede: 'Save a card once for Scout to use within your guardrails. Test mode only: use a Stripe test card.'},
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
  const required = step === 'guardrails';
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
        <div className="ws-eyebrow">STEP {props.index + 1} OF {STEP_IDS.length}</div>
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
 * happens inline (delivery) passes ``inline``: their footer only moves between steps. */
function Footer({props, step, busy, skip, inline}: {props: StepProps; step: StepId; busy: string | null; skip: () => void; inline?: boolean}) {
  const done = stepStatus(props.state, step) === 'complete';
  const required = step === 'guardrails';
  return (
    <>
      {props.onBack ? <button type="button" className="ws-btn" onClick={props.onBack} disabled={!!busy}>Back</button> : <span/>}
      <div className="ob-foot__right">
        {!done && !required && (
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
      {required && !done && <p id="ob-skip-note" className="ob-skipnote">Required: Scout can't pay for a cake until this is saved.</p>}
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

const RECONNECT_NAME: Record<string, string> = {zepto: 'Zepto', instamart: 'Swiggy Instamart', shopify: 'Shopify'};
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
      {props.state.reconnect.length > 0 && (
        <ul className="ob-reconnect" aria-label="Stores to reconnect">
          {props.state.reconnect.map(p => (
            <li key={p} className="ws-note ws-note--warn" role="status">
              <CircleAlert size={16} aria-hidden="true"/>{RECONNECT_NAME[p] ?? cap(p)} signed you out.{' '}
              <a className="ws-link" href="?view=basket">Reconnect {RECONNECT_NAME[p] ?? cap(p)}</a>
            </li>
          ))}
        </ul>
      )}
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
      <p className="ws-small ws-muted"><Check size={13} aria-hidden="true"/> Shopify: ready, no login needed.</p>
      <p className="ob-fine"><Lock size={13} aria-hidden="true"/> Scout stores only a reference to the address you chose, never the address itself.</p>
    </StepFrame>
  );
}

// ----- 4 · Guardrails --------------------------------------------------------------------------------

const MODES: ApprovalMode[] = ['approve_each', 'approve_final', 'trusted_within_limits'];
const toPaise = (v: string) => { const n = Number(v.replace(/[,\s₹]/g, '')); return Number.isFinite(n) && v.trim() ? Math.round(n * 100) : NaN; };

export function GuardrailsStep(props: StepProps) {
  const saved = stepData(props.state, 'guardrails');
  const [budget, setBudget] = useState(rupees(saved?.party_budget_paise));
  const [capItem, setCapItem] = useState(rupees(saved?.per_item_cap_paise));
  const [orderCap, setOrderCap] = useState(rupees(saved?.per_order_cap_paise));
  const [monthCap, setMonthCap] = useState(rupees(saved?.monthly_cap_paise));
  const [merchantCap, setMerchantCap] = useState(saved?.per_merchant_cap_paise ? rupees(saved.per_merchant_cap_paise) : '');
  const [autoUnder, setAutoUnder] = useState(rupees(saved?.auto_approve_under_paise ?? 0));
  const [askNew, setAskNew] = useState(saved?.ask_new_merchants ?? true);
  const [blocked, setBlocked] = useState((saved?.blocked_categories ?? []).join(', '));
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
    const o = toPaise(orderCap), m = toPaise(monthCap);
    if (Number.isNaN(o)) local.per_order_cap_paise = 'Enter an amount in rupees.';
    if (Number.isNaN(m)) local.monthly_cap_paise = 'Enter an amount in rupees.';
    if (!Number.isNaN(o) && !Number.isNaN(m) && o > m) local.per_order_cap_paise = "The per-order cap can't exceed the monthly cap.";
    const pm = merchantCap.trim() ? toPaise(merchantCap) : undefined;
    if (pm !== undefined && Number.isNaN(pm)) local.per_merchant_cap_paise = 'Enter an amount in rupees.';
    else if (pm !== undefined && !Number.isNaN(m) && pm > m) local.per_merchant_cap_paise = "Can't exceed the monthly cap.";
    const a = autoUnder.trim() ? toPaise(autoUnder) : 0;
    if (Number.isNaN(a)) local.auto_approve_under_paise = 'Enter an amount in rupees.';
    else if (!Number.isNaN(o) && a > o) local.auto_approve_under_paise = "Can't exceed the per-order cap.";
    if (Object.keys(local).length) { setErr(new OnboardingError('Some answers need another look.', 422, local)); return; }
    const blockedCategories = blocked.split(',').map(x => x.trim()).filter(Boolean);
    run('save', () => onboardingApi.save(props.buyer, 'guardrails',
      {party_budget_paise: b, per_item_cap_paise: c, approval_mode: mode, payment_mode: pay,
        per_order_cap_paise: o, monthly_cap_paise: m, auto_approve_under_paise: a,
        ...(pm !== undefined ? {per_merchant_cap_paise: pm} : {}),
        ask_new_merchants: askNew, blocked_categories: blockedCategories}), true);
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
        <div className="ob-grid">
          <Field id={id + 'o'} label="Most for any one order" hint="Scout won't pay more than this in one order." error={fields.per_order_cap_paise}>
            <span className="ob-money"><span aria-hidden="true">₹</span>
              <input id={id + 'o'} className="ob-input" inputMode="numeric" value={orderCap} onChange={e => setOrderCap(e.target.value)} placeholder="2500" {...describe(id + 'o', true, fields.per_order_cap_paise)}/>
            </span>
          </Field>
          <Field id={id + 'mo'} label="Most per month" hint="Scout won't spend more than this in a month." error={fields.monthly_cap_paise}>
            <span className="ob-money"><span aria-hidden="true">₹</span>
              <input id={id + 'mo'} className="ob-input" inputMode="numeric" value={monthCap} onChange={e => setMonthCap(e.target.value)} placeholder="10000" {...describe(id + 'mo', true, fields.monthly_cap_paise)}/>
            </span>
          </Field>
        </div>
        <Field id={id + 'pm'} label="Most per merchant each month (optional)" hint="Leave blank to use only the monthly cap." error={fields.per_merchant_cap_paise}>
          <span className="ob-money"><span aria-hidden="true">₹</span>
            <input id={id + 'pm'} className="ob-input" inputMode="numeric" value={merchantCap} onChange={e => setMerchantCap(e.target.value)} placeholder="5000" {...describe(id + 'pm', true, fields.per_merchant_cap_paise)}/>
          </span>
        </Field>
        <div className="ob-grid">
          <Field id={id + 'au'} label="Pay without asking under" hint="Anything above this needs your OK. Leave blank to be asked every time." error={fields.auto_approve_under_paise}>
            <span className="ob-money"><span aria-hidden="true">₹</span>
              <input id={id + 'au'} className="ob-input" inputMode="numeric" value={autoUnder} onChange={e => setAutoUnder(e.target.value)} placeholder="500" {...describe(id + 'au', true, fields.auto_approve_under_paise)}/>
            </span>
          </Field>
          <Field id={id + 'bc'} label="Never buy from these categories" hint="Separate with commas, for example alcohol, tobacco." error={fields.blocked_categories}>
            <input id={id + 'bc'} className="ob-input" value={blocked} onChange={e => setBlocked(e.target.value)} placeholder="alcohol, tobacco" {...describe(id + 'bc', true, fields.blocked_categories)}/>
          </Field>
        </div>
        <label className="ob-option">
          <input type="checkbox" checked={askNew} onChange={e => setAskNew(e.target.checked)}/>
          <span><strong>Ask me before a new merchant</strong><small>Scout checks with you the first time it pays someone.</small></span>
        </label>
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

// ----- 5 · Payment -----------------------------------------------------------------------------------

interface StripeElement {mount: (el: HTMLElement) => void; destroy: () => void}
interface StripeElements {
  create(type: 'payment'): StripeElement;
  create(type: 'address', o: {mode: 'billing'; defaultValues?: {address?: {country?: string}}}): StripeElement;
}
interface StripeJs {
  elements: (o: {clientSecret: string}) => StripeElements;
  confirmSetup: (o: {elements: StripeElements; redirect: 'if_required'}) => Promise<{error?: {message?: string}}>;
}
declare global { interface Window { Stripe?: (key: string) => StripeJs } }

let stripeScript: Promise<void> | null = null;
function loadStripeJs(): Promise<void> {
  if (window.Stripe) return Promise.resolve();
  stripeScript ??= new Promise((res, rej) => {
    const s = document.createElement('script');
    s.src = 'https://js.stripe.com/v3/'; s.async = true;
    s.onload = () => res(); s.onerror = () => { stripeScript = null; rej(new Error("Couldn't load Stripe.")); };
    document.head.appendChild(s);
  });
  return stripeScript;
}

export function PaymentStep(props: StepProps) {
  const done = props.state.payment.method_saved;
  const {busy, err, setErr, run, skip} = useSave(props, 'payment');
  const [session, setSession] = useState<{client_secret: string; publishable_key: string | null; mode: 'mock' | 'stripe'} | null>(null);
  const [stripe, setStripe] = useState<{js: StripeJs; elements: StripeElements} | null>(null);
  const mount = useRef<HTMLDivElement>(null);
  const addressMount = useRef<HTMLDivElement>(null);
  const fail = (m: string) => setErr(new OnboardingError(m, 0, {}, m));

  const start = async () => {
    try {
      const s = await onboardingApi.paymentSetup(props.buyer);
      setSession(s);
      if (!s.publishable_key) return; // mock mode or Stripe not configured: no card form to show
      await loadStripeJs();
      const js = window.Stripe!(s.publishable_key);
      setStripe({js, elements: js.elements({clientSecret: s.client_secret})});
    } catch (e) { fail(e instanceof Error ? e.message : "Can't start card setup right now."); }
  };
  useEffect(() => {
    if (!stripe || !mount.current) return;
    const el = stripe.elements.create('payment');
    el.mount(mount.current);
    // Name and billing address go with the card (Stripe India needs them for charges on foreign cards).
    const address = addressMount.current ? stripe.elements.create('address', {mode: 'billing', defaultValues: {address: {country: 'IN'}}}) : null;
    if (address && addressMount.current) address.mount(addressMount.current);
    return () => { el.destroy(); address?.destroy(); };
  }, [stripe]);

  const save = () => run('save', async () => {
    if (stripe) {
      // Card details go from Stripe's own fields to Stripe; Scout only hears that it worked.
      const out = await stripe.js.confirmSetup({elements: stripe.elements, redirect: 'if_required'});
      if (out.error) throw new OnboardingError(out.error.message ?? "That card didn't work.", 402, {}, out.error.message ?? "That card didn't work.");
    }
    return onboardingApi.paymentComplete(props.buyer);
  }, true);

  return (
    <StepFrame step="payment" props={props} err={err}
      footer={<Footer props={props} step="payment" busy={busy} skip={skip} inline/>}>
      {done ? (
        <p className="ws-note ob-note--ok"><Check size={16} aria-hidden="true"/>A card is saved. You won't be asked again.</p>
      ) : !session ? (
        <div className="ob-panel">
          <p className="ob-hint">Scout never sees or stores your card number. Stripe holds it and Scout only keeps a reference.</p>
          <button type="button" className="ws-btn ws-btn--primary" onClick={start} disabled={!!busy}>
            <CreditCard size={16} aria-hidden="true"/>Add a card
          </button>
        </div>
      ) : (
        <div className="ob-panel">
          {session.publishable_key ? <><div ref={mount} aria-label="Card details"/><div ref={addressMount} className="ob-address" aria-label="Name and billing address"/></>
            : session.mode === 'mock' ? <p className="ob-hint">Simulated: no card form in mock mode, so this saves a test card.</p>
              : <p className="ob-hint" role="alert">Card form unavailable: Stripe isn't configured on this server.</p>}
          <button type="button" className="ws-btn ws-btn--primary" onClick={save} disabled={!!busy || (!session.publishable_key && session.mode !== 'mock') || (!!session.publishable_key && !stripe)} aria-busy={busy === 'save'}>
            {busy === 'save' && <LoaderCircle size={16} className="ws-spin" aria-hidden="true"/>}Save card
          </button>
          <p className="ob-fine"><Lock size={13} aria-hidden="true"/> Test mode: use card 4242 4242 4242 4242, any future date and any CVC.</p>
        </div>
      )}
    </StepFrame>
  );
}

export const STEP_COMPONENTS: Record<StepId, (p: StepProps) => React.ReactElement> = {
  about_you: AboutYouStep, taste: TasteStep, delivery: DeliveryStep, guardrails: GuardrailsStep, payment: PaymentStep,
};
