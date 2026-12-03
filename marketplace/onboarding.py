"""Buyer onboarding (build plan section 1-0).

Onboarding answers live in ``buyer_agents.taste_profile`` under ``onboarding``.
Only ``preferences`` (flat ranking targets) and ``weights`` are read by ranking;
dietary rules and avoided items are hard constraints exposed through
``hard_constraints`` / ``food_hard_attributes`` / ``constraint_violations`` and are
never written as ranking preferences. Wallet and guardrail data are private
backend inputs: ``ranking_profile`` is the only view meant for ranking or models.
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


class Delivery(StrictModel):
    # Connection state and a provider-side saved-address reference only; never a raw address.
    zepto_connected: bool = False
    zepto_address_ref: Optional[str] = Field(default=None, pattern=r'^[A-Za-z0-9_-]{1,64}$')
    instamart_connected: bool = False

    @model_validator(mode='after')
    def address_needs_connection(self):
        if self.zepto_address_ref and not self.zepto_connected:
            raise ValueError('Pick a saved address only after connecting Zepto')
        return self


class Wallet(StrictModel):
    # Hedera account ID (shard.realm.num) only. Keys are never accepted or stored.
    hedera_account_id: str = Field(pattern=r'^\d{1,5}\.\d{1,5}\.\d{1,12}$')
    network: Literal['testnet'] = 'testnet'
    usdc_allowance_units: int = Field(ge=0, strict=True, description='HTS USDC allowance, 6 decimals')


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


class Identity(StrictModel):
    erc8004_agent_id: str = Field(pattern=r'^[0-9]{1,78}$')
    registry_address: Optional[str] = Field(default=None, pattern=r'^0x[0-9a-fA-F]{40}$')


STEP_MODELS = {'about_you': AboutYou, 'taste': Taste, 'delivery': Delivery,
               'wallet': Wallet, 'guardrails': Guardrails, 'identity': Identity}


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
    return {'scope': 'food',
            'dietary': [k for k in ('eggless', 'vegetarian') if diet.get(k)],
            'allergens': list(diet.get('allergies') or []),
            'avoid': list(taste.get('avoid_items') or []),
            'source': 'onboarding'}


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
    missing = [step for step in REQUIRED_BEFORE_PAYMENT if step_data(profile, step) is None]
    wallet = step_data(profile, 'wallet')
    if wallet is not None and wallet['usdc_allowance_units'] <= 0:
        missing.append('wallet.usdc_allowance_units')
    return (not missing, missing)


def state_view(buyer_id, profile) -> dict:
    steps = _onboarding(profile)['steps']
    ready, missing = ready_for_payment(profile)
    return {'buyer_id': buyer_id,
            'steps': [{'step': s, 'status': (steps.get(s) or {}).get('status', 'pending'),
                       'required_before_payment': s in REQUIRED_BEFORE_PAYMENT, 'skippable': True,
                       'data': step_data(profile, s), 'updated_at': (steps.get(s) or {}).get('updated_at')}
                      for s in STEPS],
            'ready_for_payment': ready, 'missing_for_payment': missing,
            'hard_constraints': hard_constraints(profile), 'weights': profile['weights'],
            'preferences': profile.get('preferences') or {}}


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


class OnboardingService:
    def __init__(self, db, clock=lambda: datetime.now(timezone.utc)):
        self.db, self.clock = db, clock

    def _load(self, c, buyer_id):
        row = c.one('SELECT taste_profile FROM buyer_agents WHERE buyer_id=? FOR UPDATE', (buyer_id,))
        if row is None:
            raise LookupError('Buyer not found')
        return loads(row['taste_profile'])

    def create(self, buyer_id=None) -> dict:
        buyer_id = buyer_id or str(uuid4())
        profile = ProfileInput().model_dump()
        with self.db.tx() as c:
            c.execute('INSERT INTO buyer_agents VALUES (?,?,?) ON CONFLICT (buyer_id) DO NOTHING',
                      (buyer_id, profile['name'], dumps(profile)))
            return state_view(buyer_id, self._load(c, buyer_id))

    def state(self, buyer_id) -> dict:
        with self.db.tx() as c:
            return state_view(buyer_id, self._load(c, buyer_id))

    def profile(self, buyer_id) -> dict:
        with self.db.tx() as c:
            return self._load(c, buyer_id)

    def _write(self, buyer_id, step, data, kind):
        with self.db.tx() as c:
            profile = apply_step(self._load(c, buyer_id), step, data, self.clock())
            c.execute('UPDATE buyer_agents SET name=?, taste_profile=? WHERE buyer_id=?',
                      (profile['name'], dumps(profile), buyer_id))
            # Audit the step change only; answers stay out of the event log.
            event(c, buyer_id, kind, {'step': step}, self.clock())
            return state_view(buyer_id, profile)

    def save_step(self, buyer_id, step, data: dict) -> dict:
        return self._write(buyer_id, step, data, 'onboarding.step_saved')

    def skip_step(self, buyer_id, step) -> dict:
        return self._write(buyer_id, step, None, 'onboarding.step_skipped')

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
            return state_view(buyer_id, profile)


DEMO_ANSWERS = {
    'about_you': {'name': 'Demo host', 'city': 'Bangalore', 'household_size': 3,
                  'dietary': {'vegetarian': False, 'eggless': True, 'allergies': []}},
    'taste': {'favourite_flavours': ['chocolate'], 'price_sensitivity': 'balanced'},
    'guardrails': {'party_budget_paise': 600000, 'per_item_cap_paise': 300000,
                   'approval_mode': 'approve_final', 'payment_mode': 'test'},
}


def seed_demo_user(service: OnboardingService, wallet: Optional[dict] = None,
                   identity: Optional[dict] = None) -> dict:
    """Explicit, idempotent demo onboarding. Wallet/identity stay pending unless real IDs are passed."""
    service.create(DEMO_BUYER_ID)
    for step, data in {**DEMO_ANSWERS, 'wallet': wallet, 'identity': identity}.items():
        if data is not None:
            service.save_step(DEMO_BUYER_ID, step, data)
    return service.state(DEMO_BUYER_ID)
