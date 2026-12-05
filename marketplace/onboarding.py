"""Buyer onboarding (build plan section 1-0).

Onboarding answers live in ``buyer_agents.taste_profile`` under ``onboarding``.
Only ``preferences`` (flat ranking targets) and ``weights`` are read by ranking;
dietary rules and avoided items are hard constraints exposed through
``hard_constraints`` / ``food_hard_attributes`` / ``constraint_violations`` and are
never written as ranking preferences. Wallet and guardrail data are private
backend inputs: ``ranking_profile`` is the only view meant for ranking or models.

Steps 3, 4 and 6 are never self-reported: delivery status comes from the provider
connection store through an explicit basket link (onboarding_delivery), and the
wallet allowance and ERC-8004 identity come from read-only chain reads
(onboarding_chain). ``OnboardingService.guardrails`` is the approval gate's accessor.
"""
from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timezone
from typing import Literal, Optional
from uuid import uuid4

from pydantic import Field, field_validator, model_validator

from marketplace.db import dumps, event, loads
from marketplace.models import ProfileInput, StrictModel

STEPS = ('about_you', 'taste', 'delivery', 'wallet', 'guardrails', 'identity')
REQUIRED_BEFORE_PAYMENT = ('wallet', 'guardrails')
CITY_ALIASES = {'bangalore': 'Bengaluru', 'bengaluru': 'Bengaluru', 'bombay': 'Mumbai',
                'mumbai': 'Mumbai', 'delhi': 'Delhi', 'new delhi': 'Delhi'}
DEFAULT_WEIGHTS = ProfileInput().weights
# Price sensitivity maps onto the existing five ranking weights in discovery.py.
SENSITIVITY_WEIGHTS = {
    'value': {'semantic': .30, 'price_fit': .40, 'reputation': .12, 'preference_match': .10, 'responsiveness': .08},
    'balanced': dict(DEFAULT_WEIGHTS),
    'premium': {'semantic': .35, 'price_fit': .10, 'reputation': .22, 'preference_match': .23, 'responsiveness': .10},
}
DEMO_BUYER_ID = 'buyer-onboarding-demo'
DIETARY_RULES = ('eggless', 'vegetarian')
# Refunded, disputed or timed-out deals are not evidence of a choice.
EVIDENCE_DEAL_STATES = ('AGREED', 'HELD', 'CONFIRMED', 'RELEASED')


def _terms(values, limit=20):
    out = []
    for value in values:
        term = ' '.join(str(value).split()).lower()
        if not 1 <= len(term) <= 40:
            raise ValueError('Each entry must be 1-40 characters')
        if term not in out:
            out.append(term)
    if len(out) > limit:
        raise ValueError(f'At most {limit} entries')
    return out


class Dietary(StrictModel):
    vegetarian: bool = False
    eggless: bool = False
    allergies: list[str] = Field(default_factory=list)

    @field_validator('allergies')
    @classmethod
    def normalise(cls, value):
        return _terms(value)


class AboutYou(StrictModel):
    name: str = Field(min_length=1, max_length=80)
    city: str = Field(min_length=2, max_length=80)
    dietary: Dietary = Field(default_factory=Dietary)
    household_size: int = Field(default=1, ge=1, le=20, strict=True)

    @field_validator('city')
    @classmethod
    def canonical_city(cls, value):
        value = ' '.join(value.split())
        return CITY_ALIASES.get(value.lower(), value)


class Taste(StrictModel):
    favourite_flavours: list[str] = Field(default_factory=list)
    preferred_stores: list[str] = Field(default_factory=list)
    preferred_brands: list[str] = Field(default_factory=list)
    avoid_items: list[str] = Field(default_factory=list)
    price_sensitivity: Literal['value', 'balanced', 'premium'] = 'balanced'

    @field_validator('favourite_flavours', 'preferred_stores', 'preferred_brands', 'avoid_items')
    @classmethod
    def normalise(cls, value):
        return _terms(value)


ADDRESS_REF = r'^[A-Za-z0-9_.:-]{1,200}$'  # opaque provider IDs only; spaces/commas (address text) fail


class DeliveryInput(StrictModel):
    # What the user submits. Connection state is never self-reported; it is read from the link.
    zepto_address_ref: Optional[str] = Field(default=None, pattern=ADDRESS_REF)
    instamart_address_ref: Optional[str] = Field(default=None, pattern=ADDRESS_REF)


class Delivery(DeliveryInput):
    # Stored record: refs validated against the linked provider connection they belong to.
    zepto_connection_id: Optional[str] = Field(default=None, max_length=64)
    instamart_connection_id: Optional[str] = Field(default=None, max_length=64)

    @model_validator(mode='after')
    def refs_bound_to_connection(self):
        for provider in ('zepto', 'instamart'):
            if getattr(self, f'{provider}_address_ref') and not getattr(self, f'{provider}_connection_id'):
                raise ValueError('A saved address must belong to a linked provider connection')
        return self


class WalletInput(StrictModel):
    # Hedera account ID (shard.realm.num) only. Keys and self-reported allowances are rejected.
    hedera_account_id: str = Field(pattern=r'^\d{1,5}\.\d{1,5}\.\d{1,12}$')


class Wallet(WalletInput):
    """Mirror-node observation (marketplace.onboarding_chain.observe_wallet)."""
    network: Literal['testnet'] = 'testnet'
    source: Literal['mirror_node'] = 'mirror_node'
    status: Literal['verified', 'not_found', 'unverified']
    token_id: str = Field(pattern=r'^\d{1,5}\.\d{1,5}\.\d{1,12}$')
    spender_id: str = Field(pattern=r'^\d{1,5}\.\d{1,5}\.\d{1,12}$')
    observed_at: datetime
    evm_address: Optional[str] = Field(default=None, pattern=r'^0x[0-9a-fA-F]{40}$')
    usdc_associated: Optional[bool] = None
    usdc_balance_units: Optional[int] = Field(default=None, ge=0, strict=True)
    usdc_allowance_units: Optional[int] = Field(default=None, ge=0, strict=True, description='6 decimals')
    reason: Optional[str] = Field(default=None, max_length=64)

    @model_validator(mode='after')
    def only_verified_reads_carry_values(self):
        observed = (self.usdc_associated, self.usdc_balance_units, self.usdc_allowance_units)
        if self.status != 'verified' and any(v is not None for v in observed):
            raise ValueError('An unverified wallet cannot carry chain values')
        if self.status == 'verified' and (self.usdc_associated is None or self.usdc_allowance_units is None):
            raise ValueError('A verified wallet needs observed association and allowance')
        return self


class Guardrails(StrictModel):
    party_budget_paise: int = Field(gt=0, strict=True)
    per_item_cap_paise: int = Field(gt=0, strict=True)
    approval_mode: Literal['approve_each', 'approve_final', 'trusted_within_limits'] = 'approve_final'
    # Default payment mode only. Real mode still needs a fresh per-run approval (W4 gate).
    payment_mode: Literal['test', 'real'] = 'test'

    @model_validator(mode='after')
    def cap_within_budget(self):
        if self.per_item_cap_paise > self.party_budget_paise:
            raise ValueError('Per-item cap cannot exceed the party budget')
        return self


class IdentityInput(StrictModel):
    erc8004_agent_id: str = Field(pattern=r'^[0-9]{1,78}$')


class Identity(IdentityInput):
    """ERC-8004 verification result (marketplace.onboarding_chain.observe_identity)."""
    status: Literal['verified', 'rejected', 'unverified']
    verified: bool
    verified_at: Optional[datetime] = None
    observed_at: datetime
    agent_registry: Optional[str] = Field(default=None, max_length=200)
    reasons: list[str] = Field(default_factory=list, max_length=6)
    warnings: list[str] = Field(default_factory=list, max_length=6)

    @model_validator(mode='after')
    def verified_matches_status(self):
        if self.verified != (self.status == 'verified') or self.verified != (self.verified_at is not None):
            raise ValueError('Identity verification fields are inconsistent')
        return self


# Stored-record models. Delivery, wallet and identity records are produced by the
# service from backend reads (INPUT_MODELS is what a user may submit for them).
STEP_MODELS = {'about_you': AboutYou, 'taste': Taste, 'delivery': Delivery,
               'wallet': Wallet, 'guardrails': Guardrails, 'identity': Identity}
INPUT_MODELS = {'delivery': DeliveryInput, 'wallet': WalletInput, 'identity': IdentityInput}


def _onboarding(profile):
    return (profile or {}).get('onboarding') or {'version': 1, 'steps': {}}


def step_data(profile, step):
    entry = _onboarding(profile)['steps'].get(step) or {}
    return entry.get('data') if entry.get('status') == 'complete' else None


def hard_constraints(profile) -> dict:
    """Dietary rules, allergies and avoided items as non-negotiable filters for food lines."""
    about = step_data(profile, 'about_you') or {}
    taste = step_data(profile, 'taste') or {}
    diet = about.get('dietary') or {}
    confirmed = confirmed_dietary(profile)
    return {'scope': 'food',
            'dietary': [k for k in ('eggless', 'vegetarian') if diet.get(k) or k in confirmed],
            'allergens': list(diet.get('allergies') or []),
            'avoid': list(taste.get('avoid_items') or []),
            'source': 'onboarding'}


def confirmed_dietary(profile) -> set[str]:
    """Dietary rules the buyer confirmed from a post-task suggestion and has not yet replaced by
    saving step 1 (once ``about_you`` is saved, the step is the only source of truth)."""
    return {s['value'] for s in _onboarding(profile).get('confirmed_suggestions') or []
            if s.get('attribute') == 'dietary' and s.get('value') in DIETARY_RULES and not s.get('superseded_at')}


def food_hard_attributes(profile) -> dict[str, str]:
    """Values for NeedInput.hard_attributes on food lines (exact match in discovery SQL)."""
    return {rule: 'true' for rule in hard_constraints(profile)['dietary']}


def constraint_violations(profile, attributes: dict, title: str = '') -> list[str]:
    """Reasons a food offer must be rejected (not ranked lower) for this profile."""
    rules, attrs = hard_constraints(profile), {k.lower(): str(v).lower() for k, v in (attributes or {}).items()}
    text = ' '.join([title or '', attrs.get('contains', ''), attrs.get('allergens', ''),
                     attrs.get('ingredients', '')]).lower()
    found = [f'not {rule}' for rule in rules['dietary'] if attrs.get(rule) not in ('true', 'yes', '1')]
    found += [f'contains {a}' for a in rules['allergens'] if re.search(rf'\b{re.escape(a)}\b', text)]
    found += [f'avoided item {a}' for a in rules['avoid'] if re.search(rf'\b{re.escape(a)}\b', text)]
    return found


def ranking_profile(profile) -> dict:
    """The only profile view intended for ranking/models: no guardrails, wallet or diet."""
    return {'preferences': dict(profile.get('preferences') or {}), 'weights': dict(profile['weights'])}


def ready_for_payment(profile) -> tuple[bool, list[str]]:
    """Wallet must be observed on chain with a positive USDC allowance to the collector."""
    from marketplace.onboarding_chain import COLLECTOR_ID
    missing = [step for step in REQUIRED_BEFORE_PAYMENT if step_data(profile, step) is None]
    wallet = step_data(profile, 'wallet')
    if wallet is not None:
        if wallet.get('status') != 'verified':
            missing.append(f"wallet.{wallet.get('status') or 'unverified'}")
        elif wallet.get('spender_id') != COLLECTOR_ID:
            missing.append('wallet.spender_id')
        elif not wallet.get('usdc_associated'):
            missing.append('wallet.usdc_association')
        elif not isinstance(wallet.get('usdc_allowance_units'), int) or wallet['usdc_allowance_units'] <= 0:
            missing.append('wallet.usdc_allowance_units')
    return (not missing, missing)


class GuardrailsMissing(LookupError):
    pass


def guardrails_view(profile) -> dict:
    """Private, backend-only guardrails for the approval gate. Re-validates cap <= budget."""
    data = step_data(profile, 'guardrails')
    if data is None:
        raise GuardrailsMissing('Guardrails are not set for this buyer')
    g = Guardrails.model_validate(data)
    return {'budget_paise': g.party_budget_paise, 'per_item_cap_paise': g.per_item_cap_paise,
            'approval_mode': g.approval_mode, 'payment_mode': g.payment_mode}


def chain_links(profile) -> dict:
    """Public HashScan (testnet explorer) links for the observed wallet and identity."""
    from marketplace.onboarding_chain import COLLECTOR_ID
    from marketplace.onchain.escrow_config import HASHSCAN
    from marketplace.onchain.identity_registration import IDENTITY_REGISTRY
    wallet = step_data(profile, 'wallet') or {}
    return {'wallet_account': f"{HASHSCAN}/account/{wallet['hedera_account_id']}" if wallet else None,
            'payment_collector': f'{HASHSCAN}/contract/{COLLECTOR_ID}',
            'identity_registry': f'{HASHSCAN}/contract/{IDENTITY_REGISTRY}'}


def state_view(buyer_id, profile, connections: Optional[dict] = None) -> dict:
    from marketplace.onboarding_delivery import delivery_status
    steps = _onboarding(profile)['steps']
    ready, missing = ready_for_payment(profile)
    return {'buyer_id': buyer_id,
            'steps': [{'step': s, 'status': (steps.get(s) or {}).get('status', 'pending'),
                       'required_before_payment': s in REQUIRED_BEFORE_PAYMENT, 'skippable': True,
                       'data': step_data(profile, s), 'updated_at': (steps.get(s) or {}).get('updated_at')}
                      for s in STEPS],
            'delivery': delivery_status(_onboarding(profile).get('basket_link'), connections,
                                        step_data(profile, 'delivery')),
            'ready_for_payment': ready, 'missing_for_payment': missing,
            'hard_constraints': hard_constraints(profile), 'weights': profile['weights'],
            'preferences': profile.get('preferences') or {}, 'links': chain_links(profile)}


def _derived_preferences(taste: dict) -> dict[str, str]:
    derived = {}
    if taste['favourite_flavours']: derived['flavour'] = taste['favourite_flavours'][0]
    if taste['preferred_brands']: derived['brand'] = taste['preferred_brands'][0]
    return derived


def apply_step(profile, step, data, now) -> dict:
    """Pure update of a taste_profile dict. ``data=None`` skips the step."""
    if step not in STEP_MODELS:
        raise LookupError(f'Unknown onboarding step: {step}')
    profile = loads(dumps(profile))
    onboarding = profile.setdefault('onboarding', {'version': 1, 'steps': {}})
    if data is None:
        if (onboarding['steps'].get(step) or {}).get('status') == 'complete':
            raise ValueError('Step is already complete; edit it instead of skipping')
        onboarding['steps'][step] = {'status': 'skipped', 'updated_at': now.isoformat()}
        return profile
    clean = STEP_MODELS[step].model_validate(data).model_dump(mode='json')
    onboarding['steps'][step] = {'status': 'complete', 'data': clean, 'updated_at': now.isoformat()}
    if step == 'about_you':
        profile['name'] = clean['name']
        for saved in onboarding.get('confirmed_suggestions') or []:
            if saved.get('attribute') == 'dietary' and not saved.get('superseded_at'):
                saved['superseded_at'] = now.isoformat()  # step 1 now owns the dietary rules
    if step == 'taste':
        prefs = {k: v for k, v in (profile.get('preferences') or {}).items()
                 if k not in onboarding.get('derived_preference_keys', [])}
        derived = _derived_preferences(clean)
        profile['preferences'] = {**prefs, **derived}
        onboarding['derived_preference_keys'] = sorted(derived)
        profile['weights'] = ProfileInput(weights=SENSITIVITY_WEIGHTS[clean['price_sensitivity']]).weights
    ProfileInput.model_validate({k: profile[k] for k in ('name', 'preferences', 'weights')})
    return profile


def propose_preference_updates(selections: list[dict], min_count: int = 2) -> list[dict]:
    """Post-party stub: suggest attribute values chosen repeatedly. Nothing is saved here."""
    seen = Counter((k, str(v).lower()) for s in selections for k, v in (s.get('attributes') or {}).items()
                   if k in ('flavour', 'brand'))
    return [{'attribute': k, 'value': v, 'evidence': [s['deal_id'] for s in selections
             if str((s.get('attributes') or {}).get(k, '')).lower() == v],
             'message': f'You chose {k} "{v}" {n} times'} for (k, v), n in sorted(seen.items()) if n >= min_count]


def task_selections(c, buyer_id) -> list[dict]:
    """Read-only: one selection per cake line with a live deal, across this buyer's tasks.

    Reads the task events (``party.private`` plans and ``task.line_sourced`` records) and the
    ``deals`` table; nothing is written. Each selection carries the deal as evidence.
    """
    from marketplace.party_api import PRIVATE_KIND
    from marketplace.tasks import SOURCED_KIND
    rows = c.all("SELECT aggregate_id, payload, created_at FROM events WHERE kind=? AND payload->'plan'->>'buyer_id'=?",
                 (PRIVATE_KIND, buyer_id))
    plans = {}
    for r in rows:  # the latest private plan per task wins
        plans[r['aggregate_id']] = loads(r['payload'])['plan']
    out = []
    for task_id, plan in plans.items():
        cakes = {l['line_id']: l for l in plan.get('lines') or [] if l.get('kind') == 'cake'}
        if not cakes:
            continue
        sourced = c.all('SELECT payload FROM events WHERE aggregate_id=? AND kind=?', (task_id, SOURCED_KIND))
        for rec in (loads(r['payload']) for r in sourced):
            line = cakes.get(rec.get('line_id'))
            if line is None or not rec.get('need_id'):
                continue
            deal = c.one('SELECT deal_id, state FROM deals WHERE need_id=?', (rec['need_id'],))
            if deal is None or deal['state'] not in EVIDENCE_DEAL_STATES:
                continue
            cons = line.get('constraints') or {}
            out.append({'task_id': task_id, 'deal_id': deal['deal_id'],
                        'attributes': {'flavour': cons['flavour']} if cons.get('flavour') else {},
                        'dietary': [r for r in DIETARY_RULES if cons.get(r) is True]})
    return out


def _times(n: int) -> str:
    return {1: 'once', 2: 'twice'}.get(n, f'{n} times')


def task_suggestions(profile, selections: list[dict], task_id: str) -> list[dict]:
    """Suggestions for one finished task, from that task's own choices; nothing is saved here.

    A flavour is suggested when it was chosen at least twice (``propose_preference_updates``) and
    is not already a favourite; a dietary rule when this task's cake followed it but the profile
    does not. Each suggestion has a stable ``id`` the client echoes back to confirm it.
    """
    current = [s for s in selections if s['task_id'] == task_id]
    if not current:
        return []
    taste = step_data(profile, 'taste') or {}
    favourites = set(taste.get('favourite_flavours') or [])
    saved = {(s.get('attribute'), s.get('value')) for s in _onboarding(profile).get('confirmed_suggestions') or []}
    here = {str(s['attributes'].get('flavour', '')).lower() for s in current}
    out = []
    for p in propose_preference_updates(selections):
        if p['attribute'] != 'flavour' or p['value'] not in here or p['value'] in favourites:
            continue
        out.append({'id': f"flavour:{p['value']}", 'attribute': 'flavour', 'value': p['value'],
                    'evidence': p['evidence'], 'title': f"Make {p['value']} your go-to cake flavour",
                    'message': f"You chose {p['value']} {_times(len(p['evidence']))}"})
    rules = hard_constraints(profile)['dietary']
    for rule in DIETARY_RULES:
        picks = [s['deal_id'] for s in current if rule in s['dietary']]
        if picks and rule not in rules and ('dietary', rule) not in saved:
            out.append({'id': f'dietary:{rule}', 'attribute': 'dietary', 'value': rule, 'evidence': picks,
                        'title': f'Always ask for {rule} cakes',
                        'message': f'This cake was {rule}'})
    return out


def apply_confirmed(profile, chosen: list[dict], now) -> dict:
    """Turns confirmed suggestions into onboarding answers the planner already reads."""
    for s in chosen:
        if s['attribute'] == 'flavour':
            taste = step_data(profile, 'taste') or {}
            flavours = [s['value']] + [f for f in taste.get('favourite_flavours') or [] if f != s['value']]
            profile = apply_step(profile, 'taste', {**taste, 'favourite_flavours': flavours[:20]}, now)
        elif s['attribute'] == 'dietary':
            about = step_data(profile, 'about_you')
            if about is not None:  # otherwise the confirmed rule itself is read by hard_constraints
                about = {**about, 'dietary': {**about['dietary'], s['value']: True}}
                profile = apply_step(profile, 'about_you', about, now)
    return profile


class SuggestionAnswer(StrictModel):
    task_id: str = Field(min_length=1, max_length=100)
    ids: list[str] = Field(default_factory=list, max_length=10)
    save: bool


_DEFAULT = object()


class OnboardingService:
    """Steps 3, 4 and 6 are recorded from backend reads, never from client claims.

    ``mirror`` (Hedera mirror node), ``identity_verifier`` (ERC-8004) and
    ``connections`` (basket provider connections by owner) are injectable.
    Chain and connection reads happen outside the database transaction.
    """

    def __init__(self, db, clock=lambda: datetime.now(timezone.utc), *, mirror=None,
                 identity_verifier=_DEFAULT, connections=None):
        from marketplace.onboarding_chain import MirrorNode, default_identity_verifier
        from marketplace.onboarding_delivery import PostgresConnectionReader
        self.db, self.clock = db, clock
        self.mirror = mirror or MirrorNode()
        self.identity_verifier = default_identity_verifier() if identity_verifier is _DEFAULT else identity_verifier
        self.connections = connections or PostgresConnectionReader(db)

    def _load(self, c, buyer_id, lock=True):
        row = c.one('SELECT taste_profile FROM buyer_agents WHERE buyer_id=?' + (' FOR UPDATE' if lock else ''),
                    (buyer_id,))
        if row is None:
            raise LookupError('Buyer not found')
        return loads(row['taste_profile'])

    def _read(self, buyer_id):
        with self.db.tx() as c:
            return self._load(c, buyer_id, lock=False)

    def _view(self, buyer_id, profile):
        link = _onboarding(profile).get('basket_link')
        return state_view(buyer_id, profile, self.connections(link['owner_id']) if link else None)

    def create(self, buyer_id=None) -> dict:
        buyer_id = buyer_id or str(uuid4())
        profile = ProfileInput().model_dump()
        with self.db.tx() as c:
            c.execute('INSERT INTO buyer_agents VALUES (?,?,?) ON CONFLICT (buyer_id) DO NOTHING',
                      (buyer_id, profile['name'], dumps(profile)))
            profile = self._load(c, buyer_id)
        return self._view(buyer_id, profile)

    def state(self, buyer_id) -> dict:
        return self._view(buyer_id, self._read(buyer_id))

    def profile(self, buyer_id) -> dict:
        return self._read(buyer_id)

    def guardrails(self, buyer_id) -> dict:
        """Read-only accessor for the approval gate: budget_paise, per_item_cap_paise,
        approval_mode, payment_mode. Raises GuardrailsMissing (a LookupError) when unset."""
        return guardrails_view(self._read(buyer_id))

    def _write(self, buyer_id, step, data, kind, link_owner=None, status=None):
        with self.db.tx() as c:
            current = self._load(c, buyer_id)
            if link_owner is not None and (_onboarding(current).get('basket_link') or {}).get('owner_id') != link_owner:
                raise ValueError('The basket link changed; try again')
            profile = apply_step(current, step, data, self.clock())
            c.execute('UPDATE buyer_agents SET name=?, taste_profile=? WHERE buyer_id=?',
                      (profile['name'], dumps(profile), buyer_id))
            # Audit the step change only; answers, budgets and addresses stay out of the event log.
            event(c, buyer_id, kind, {'step': step} | ({'status': status} if status else {}), self.clock())
        return self._view(buyer_id, profile)

    def _verified_record(self, buyer_id, step, data):
        from marketplace.onboarding_chain import observe_identity, observe_wallet
        from marketplace.onboarding_delivery import validated_refs
        clean = INPUT_MODELS[step].model_validate(data)
        profile = self._read(buyer_id)
        if step == 'wallet':
            return observe_wallet(clean.hedera_account_id, self.mirror, self.clock()), None
        if step == 'identity':
            wallet = step_data(profile, 'wallet') or {}
            return observe_identity(clean.erc8004_agent_id, self.identity_verifier, self.clock(),
                                    wallet.get('evm_address')), None
        link = _onboarding(profile).get('basket_link')
        if not link:
            raise ValueError('Link your basket account before saving delivery')
        return validated_refs(clean.model_dump(), self.connections(link['owner_id'])), link['owner_id']

    def save_step(self, buyer_id, step, data: dict) -> dict:
        if step not in STEP_MODELS:
            raise LookupError(f'Unknown onboarding step: {step}')
        owner = None
        if step in INPUT_MODELS:
            data, owner = self._verified_record(buyer_id, step, data)
        return self._write(buyer_id, step, data, 'onboarding.step_saved', owner,
                           data.get('status') if step in ('wallet', 'identity') else None)

    def refresh_wallet(self, buyer_id) -> dict:
        """Re-reads the saved wallet account on chain (e.g. after the user grants an allowance)."""
        wallet = step_data(self._read(buyer_id), 'wallet')
        if wallet is None:
            raise LookupError('No wallet saved for this buyer')
        return self.save_step(buyer_id, 'wallet', {'hedera_account_id': wallet['hedera_account_id']})

    def skip_step(self, buyer_id, step) -> dict:
        return self._write(buyer_id, step, None, 'onboarding.step_skipped')

    def link_basket(self, buyer_id, owner: str) -> dict:
        """Explicit opt-in link to an authenticated basket owner. Never inferred."""
        if not isinstance(owner, str) or not owner:
            raise ValueError('An authenticated basket owner is required')
        with self.db.tx() as c:
            profile = self._load(c, buyer_id)
            onboarding = profile.setdefault('onboarding', {'version': 1, 'steps': {}})
            existing = onboarding.get('basket_link')
            if existing and existing['owner_id'] != owner:
                raise ValueError('This buyer is linked to another basket account; unlink it first')
            if not existing:
                onboarding['basket_link'] = {'owner_id': owner, 'linked_at': self.clock().isoformat()}
                c.execute('UPDATE buyer_agents SET taste_profile=? WHERE buyer_id=?', (dumps(profile), buyer_id))
                event(c, buyer_id, 'onboarding.basket_linked', {'step': 'delivery'}, self.clock())
        return self._view(buyer_id, profile)

    def unlink_basket(self, buyer_id, owner: str) -> dict:
        with self.db.tx() as c:
            profile = self._load(c, buyer_id)
            onboarding = profile.setdefault('onboarding', {'version': 1, 'steps': {}})
            if (onboarding.get('basket_link') or {}).get('owner_id') != owner:
                raise LookupError('No link to this basket account')
            onboarding.pop('basket_link')
            c.execute('UPDATE buyer_agents SET taste_profile=? WHERE buyer_id=?', (dumps(profile), buyer_id))
            event(c, buyer_id, 'onboarding.basket_unlinked', {'step': 'delivery'}, self.clock())
        return self._view(buyer_id, profile)

    def confirm_suggestions(self, buyer_id, suggestions: list[dict], confirmed: bool) -> dict:
        """Saves proposed preferences only on explicit confirmation, with their evidence."""
        with self.db.tx() as c:
            profile = self._load(c, buyer_id)
            if confirmed and suggestions:
                saved = profile.setdefault('onboarding', {'version': 1, 'steps': {}}).setdefault('confirmed_suggestions', [])
                saved += [{'attribute': s['attribute'], 'value': s['value'], 'evidence': list(s['evidence']),
                           'confirmed_at': self.clock().isoformat()} for s in suggestions]
                c.execute('UPDATE buyer_agents SET taste_profile=? WHERE buyer_id=?', (dumps(profile), buyer_id))
                event(c, buyer_id, 'onboarding.suggestions_confirmed', {'count': len(suggestions)}, self.clock())
        return self._view(buyer_id, profile)

    def task_suggestions(self, buyer_id, task_id) -> dict:
        """Read-only proposal for a finished task. ``answered`` once the buyer saved or declined."""
        with self.db.tx() as c:
            profile = self._load(c, buyer_id, lock=False)
            selections = task_selections(c, buyer_id)
            owned = c.one("SELECT 1 AS ok FROM events WHERE aggregate_id=? AND kind='party.private' "
                          "AND payload->'plan'->>'buyer_id'=?", (task_id, buyer_id))
        if owned is None:
            raise LookupError('Task not found')
        answered = task_id in (_onboarding(profile).get('suggestion_tasks_answered') or [])
        return {'task_id': task_id, 'answered': answered,
                'suggestions': [] if answered else task_suggestions(profile, selections, task_id)}

    def answer_task_suggestions(self, buyer_id, answer: dict) -> dict:
        """Save (some of) a task's suggestions, or decline them. Values are recomputed on the
        server from the task's deals; the client only names suggestion IDs."""
        answer = SuggestionAnswer.model_validate(answer)
        proposal = self.task_suggestions(buyer_id, answer.task_id)
        if proposal['answered']:
            raise ValueError('You already answered these suggestions')
        by_id = {s['id']: s for s in proposal['suggestions']}
        if answer.save and (not answer.ids or any(i not in by_id for i in answer.ids)):
            raise ValueError('That suggestion is no longer available; refresh and try again')
        chosen = [by_id[i] for i in dict.fromkeys(answer.ids)] if answer.save else []
        now = self.clock()
        with self.db.tx() as c:
            profile = self._load(c, buyer_id)
            onboarding = profile.setdefault('onboarding', {'version': 1, 'steps': {}})
            answered = onboarding.setdefault('suggestion_tasks_answered', [])
            if answer.task_id in answered:
                raise ValueError('You already answered these suggestions')
            answered.append(answer.task_id)
            if chosen:
                onboarding.setdefault('confirmed_suggestions', []).extend(
                    {'attribute': s['attribute'], 'value': s['value'], 'evidence': list(s['evidence']),
                     'task_id': answer.task_id, 'confirmed_at': now.isoformat()} for s in chosen)
                profile = apply_confirmed(profile, chosen, now)
            c.execute('UPDATE buyer_agents SET name=?, taste_profile=? WHERE buyer_id=?',
                      (profile['name'], dumps(profile), buyer_id))
            # Counts only: flavours and dietary rules stay out of the event log.
            event(c, buyer_id, 'onboarding.suggestions_answered', {'saved': len(chosen)}, now)
        return {'task_id': answer.task_id, 'answered': True, 'saved': [s['id'] for s in chosen],
                'suggestions': [], 'state': self._view(buyer_id, profile)}

    def use_saved_addresses(self, buyer_id, providers: list[str]) -> dict:
        """Step 3 without typing a reference: store the address the buyer already chose in the
        linked basket for each provider. Only opaque IDs are read and stored, never address text."""
        from marketplace.onboarding_delivery import PROVIDERS, saved_address_id
        wanted = list(dict.fromkeys(providers))
        if not wanted or any(p not in PROVIDERS for p in wanted):
            raise ValueError('Choose zepto and/or instamart')
        profile = self._read(buyer_id)
        link = _onboarding(profile).get('basket_link')
        if not link:
            raise ValueError('Link your basket account before saving delivery')
        connections = self.connections(link['owner_id']) or {}
        current = step_data(profile, 'delivery') or {}
        refs = {}
        for p in PROVIDERS:
            row = connections.get(p) if isinstance(connections.get(p), dict) else {}
            saved = saved_address_id(row)
            if p in wanted and saved is None:
                raise ValueError(f'Choose a saved {p} address in the basket first')
            # Other providers keep their saved reference only while it still matches the basket.
            keep = current.get(f'{p}_address_ref') if current.get(f'{p}_address_ref') == saved else None
            refs[f'{p}_address_ref'] = saved if p in wanted else keep
        return self.save_step(buyer_id, 'delivery', refs)


DEMO_ANSWERS = {
    'about_you': {'name': 'Demo host', 'city': 'Bangalore', 'household_size': 3,
                  'dietary': {'vegetarian': False, 'eggless': True, 'allergies': []}},
    'taste': {'favourite_flavours': ['chocolate'], 'price_sensitivity': 'balanced'},
    'guardrails': {'party_budget_paise': 600000, 'per_item_cap_paise': 300000,
                   'approval_mode': 'approve_final', 'payment_mode': 'test'},
}


# The real Day 2 buyer agent: payer account and its ERC-8004 registration (deployments/).
DEMO_WALLET = {'hedera_account_id': '0.0.11711200'}
DEMO_IDENTITY = {'erc8004_agent_id': '205'}


def seed_demo_user(service: OnboardingService, wallet: Optional[dict] = None,
                   identity: Optional[dict] = None) -> dict:
    """Explicit, idempotent demo onboarding. Wallet/identity stay pending unless real IDs are
    passed (e.g. DEMO_WALLET / DEMO_IDENTITY); both are then verified by chain reads."""
    service.create(DEMO_BUYER_ID)
    for step, data in {**DEMO_ANSWERS, 'wallet': wallet, 'identity': identity}.items():
        if data is not None:
            service.save_step(DEMO_BUYER_ID, step, data)
    return service.state(DEMO_BUYER_ID)
