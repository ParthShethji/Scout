"""Pure onboarding rules (no database)."""
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from marketplace.models import NeedInput, ProfileInput
from marketplace.onboarding import (DEMO_ANSWERS, SENSITIVITY_WEIGHTS, apply_step, constraint_violations,
                                    food_hard_attributes, hard_constraints, propose_preference_updates,
                                    ranking_profile, ready_for_payment, state_view)

NOW = datetime(2026, 12, 3, tzinfo=timezone.utc)


def wallet(allowance=50_000_000, **extra):
    record = {'hedera_account_id': '0.0.5005', 'status': 'verified', 'token_id': '0.0.429274',
              'spender_id': '0.0.11711193', 'observed_at': NOW.isoformat(), 'usdc_associated': True,
              'usdc_balance_units': 1_000_000, 'usdc_allowance_units': allowance}
    return record | extra


def fresh():
    return ProfileInput().model_dump()


def onboarded(**steps):
    profile = fresh()
    for step, data in steps.items():
        profile = apply_step(profile, step, data, NOW)
    return profile


def test_eggless_is_a_hard_constraint_not_a_ranking_preference():
    profile = onboarded(about_you=DEMO_ANSWERS['about_you'], taste=DEMO_ANSWERS['taste'])
    assert hard_constraints(profile)['dietary'] == ['eggless']
    assert food_hard_attributes(profile) == {'eggless': 'true'}
    assert 'eggless' not in profile['preferences'] and 'eggless' not in str(profile['weights'])
    assert profile['preferences'] == {'flavour': 'chocolate'}
    # The hard attributes plug straight into the existing discovery filter field.
    need = NeedInput(text='birthday cake', hard_attributes=food_hard_attributes(profile),
                     limits=dict(max_amount=600000, allowed_rails=['crypto'], expires_at=NOW))
    assert need.hard_attributes == {'eggless': 'true'}


def test_conflicting_offer_is_rejected_by_violations():
    profile = onboarded(about_you={'name': 'A', 'city': 'Bangalore',
                                   'dietary': {'eggless': True, 'allergies': ['Peanut']}},
                        taste={'avoid_items': ['fondant']})
    assert constraint_violations(profile, {'eggless': 'true'}, 'Chocolate truffle cake') == []
    assert constraint_violations(profile, {'eggless': 'false'}, 'Chocolate cake') == ['not eggless']
    assert constraint_violations(profile, {'eggless': 'true', 'contains': 'peanut, milk'}, 'Fondant cake') == [
        'contains peanut', 'avoided item fondant']
    assert constraint_violations(fresh(), {}, 'Any cake') == []


def test_price_sensitivity_maps_to_existing_weights():
    for level, expected in SENSITIVITY_WEIGHTS.items():
        profile = onboarded(taste={'price_sensitivity': level})
        assert set(profile['weights']) == set(ProfileInput().weights)
        assert profile['weights'] == pytest.approx(expected)
    value, premium = (onboarded(taste={'price_sensitivity': p})['weights'] for p in ('value', 'premium'))
    assert value['price_fit'] > premium['price_fit'] and premium['preference_match'] > value['preference_match']


def test_retaste_replaces_derived_preferences_only():
    profile = fresh() | {'preferences': {'storage': '256GB'}}
    profile = apply_step(profile, 'taste', {'favourite_flavours': ['Vanilla'], 'preferred_brands': ['Theobroma']}, NOW)
    assert profile['preferences'] == {'storage': '256GB', 'flavour': 'vanilla', 'brand': 'theobroma'}
    profile = apply_step(profile, 'taste', {'favourite_flavours': ['chocolate']}, NOW)
    assert profile['preferences'] == {'storage': '256GB', 'flavour': 'chocolate'}


def test_city_alias_and_validation():
    assert onboarded(about_you={'name': 'A', 'city': 'bangalore'})['onboarding']['steps']['about_you']['data']['city'] == 'Bengaluru'
    with pytest.raises(ValidationError):
        apply_step(fresh(), 'about_you', {'name': 'A', 'city': 'Pune', 'household_size': 0}, NOW)
    with pytest.raises(ValidationError):
        apply_step(fresh(), 'about_you', {'name': 'A', 'city': 'Pune', 'ssn': 'x'}, NOW)
    with pytest.raises(LookupError):
        apply_step(fresh(), 'payment', {}, NOW)


def test_private_step_fields_reject_secrets_and_raw_addresses():
    with pytest.raises(ValidationError):  # private key instead of account ID
        apply_step(fresh(), 'wallet', wallet(hedera_account_id='302e020100300506032b6570'), NOW)
    with pytest.raises(ValidationError):
        apply_step(fresh(), 'wallet', wallet(private_key='x'), NOW)
    with pytest.raises(ValidationError):  # an unverified read can never carry an allowance
        apply_step(fresh(), 'wallet', wallet(status='unverified'), NOW)
    with pytest.raises(ValidationError):  # raw address text is not a saved-address reference
        apply_step(fresh(), 'delivery', {'zepto_address_ref': '12 MG Road, Bengaluru', 'zepto_connection_id': 'c1'}, NOW)
    with pytest.raises(ValidationError):  # self-reported connection flags are gone
        apply_step(fresh(), 'delivery', {'zepto_connected': True}, NOW)
    with pytest.raises(ValidationError):  # a ref must belong to a provider connection
        apply_step(fresh(), 'delivery', {'zepto_address_ref': 'addr_1'}, NOW)
    with pytest.raises(ValidationError):
        apply_step(fresh(), 'guardrails', {'party_budget_paise': 100, 'per_item_cap_paise': 200}, NOW)
    with pytest.raises(ValidationError):
        apply_step(fresh(), 'identity', {'erc8004_agent_id': 'abc'}, NOW)


def test_guardrail_defaults_and_payment_readiness():
    profile = onboarded(guardrails={'party_budget_paise': 600000, 'per_item_cap_paise': 300000})
    data = profile['onboarding']['steps']['guardrails']['data']
    assert (data['approval_mode'], data['payment_mode']) == ('approve_final', 'test')
    assert ready_for_payment(fresh()) == (False, ['wallet', 'guardrails'])
    assert ready_for_payment(profile) == (False, ['wallet'])
    zero = apply_step(profile, 'wallet', wallet(0), NOW)
    assert ready_for_payment(zero) == (False, ['wallet.usdc_allowance_units'])
    unverified = apply_step(profile, 'wallet', wallet(None, status='unverified', usdc_associated=None,
                                                      usdc_balance_units=None, reason='mirror_ConnectError'), NOW)
    assert ready_for_payment(unverified) == (False, ['wallet.unverified'])
    other_spender = apply_step(profile, 'wallet', wallet(spender_id='0.0.1'), NOW)
    assert ready_for_payment(other_spender) == (False, ['wallet.spender_id'])
    ready = apply_step(profile, 'wallet', wallet(), NOW)
    assert ready_for_payment(ready) == (True, [])
    # Skipping is allowed but never satisfies the payment requirement.
    assert ready_for_payment(apply_step(fresh(), 'wallet', None, NOW))[1] == ['wallet', 'guardrails']


def test_skip_rules_and_state_view():
    profile = apply_step(fresh(), 'delivery', None, NOW)
    view = state_view('b1', profile)
    statuses = {s['step']: s['status'] for s in view['steps']}
    assert statuses == {'about_you': 'pending', 'taste': 'pending', 'delivery': 'skipped',
                        'wallet': 'pending', 'guardrails': 'pending', 'identity': 'pending'}
    assert [s['step'] for s in view['steps'] if s['required_before_payment']] == ['wallet', 'guardrails']
    assert view['delivery']['state'] == 'not_linked'
    profile = apply_step(profile, 'delivery', {'zepto_address_ref': 'addr_1', 'zepto_connection_id': 'c1'}, NOW)
    with pytest.raises(ValueError, match='already complete'):
        apply_step(profile, 'delivery', None, NOW)


def test_ranking_profile_excludes_private_onboarding():
    profile = onboarded(about_you=DEMO_ANSWERS['about_you'], guardrails=DEMO_ANSWERS['guardrails'],
                        wallet=wallet(1))
    view = str(ranking_profile(profile))
    assert '600000' not in view and '0.0.5005' not in view and 'eggless' not in view


def test_suggestions_are_proposals_only():
    picks = [{'deal_id': 'd1', 'attributes': {'flavour': 'Chocolate'}},
             {'deal_id': 'd2', 'attributes': {'flavour': 'chocolate', 'brand': 'X'}}]
    assert propose_preference_updates(picks) == [{'attribute': 'flavour', 'value': 'chocolate',
                                                  'evidence': ['d1', 'd2'],
                                                  'message': 'You chose flavour "chocolate" 2 times'}]
