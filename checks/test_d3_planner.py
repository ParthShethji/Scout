"""Party planner (W4a) unit tests: no database, no network, fake model client only."""
import json
import re
from datetime import datetime, timezone

import pytest

from marketplace.models import ProfileInput
from marketplace.onboarding import DEMO_ANSWERS, apply_step
from marketplace.party_api import configured_client
from marketplace.party_planner import (IST, PartyDraft, build_plan, delivery_slot, extract_budget, extract_event_at,
                                       model_text, public_view)
from marketplace.providers import parser_input
from marketplace.sellers import SELLERS

DEMO = ("I'm organizing a birthday party for 15 people this Saturday at 7pm in Bangalore. "
        "Budget ₹6,000. Chocolate eggless cake, and some decorations.")
NOW = datetime(2026, 12, 3, 10, 0, tzinfo=IST)  # Thursday


def profile(eggless=True):
    answers = json.loads(json.dumps(DEMO_ANSWERS))
    answers['about_you']['dietary']['eggless'] = eggless
    out = ProfileInput().model_dump()
    for step, data in answers.items():
        out = apply_step(out, step, data, NOW)
    return out


class FakeClient:
    def __init__(self, reply=None, error=None):
        self.reply, self.error, self.calls = reply, error, []

    def complete(self, schema, system, data):
        self.calls.append((schema, system, data))
        if self.error:
            raise self.error
        return self.reply


def test_demo_template_plan():
    plan = build_plan('buyer', DEMO, profile(), NOW, honoree='Riya', party_id='party-demo')
    assert plan.planner == 'template' and plan.occasion == 'birthday' and plan.honoree == 'Riya'
    assert plan.guests == 15 and plan.city == 'Bengaluru' and plan.budget_paise == 600000
    assert plan.event_at == datetime(2026, 12, 5, 19, 0, tzinfo=IST)
    kinds = {l.kind: l for l in plan.lines}
    cake = kinds['cake']
    assert cake.source_tier == 'p2p' and cake.provider == 'crumbs'
    assert plan.cake_request() == {'flavour': 'chocolate', 'guests': 15, 'eggless': True,
                                   'message': 'Happy Birthday Riya', 'delivery_date': '2026-12-05',
                                   'delivery_window': '16:00-18:00', 'city': 'Bengaluru'}
    deco = kinds['decorations']
    assert deco.source_tier == 'quick_commerce' and not deco.optional
    assert {i.phrase: i.quantity for i in deco.items} == {'balloons': 2, 'happy birthday banner': 1, 'birthday candles': 1, 'party poppers': 3}
    assert kinds['snacks'].optional and kinds['drinks'].optional
    assert sum(l.budget_share_paise for l in plan.lines) <= plan.budget_paise
    # The demo cake (quote ₹2,400, settles ₹2,050) fits its share and quotes cleanly.
    quote = SELLERS['crumbs'].shop.quote(plan.cake_request(), NOW)
    assert quote['status'] == 'quoted' and 205000 <= quote['price_paise'] <= cake.budget_share_paise == 240000


def test_profile_eggless_is_a_hard_constraint():
    text = DEMO.replace(' eggless', '')
    assert build_plan('b', text, profile(eggless=True), NOW).cake_request()['eggless'] is True
    plan = build_plan('b', text, profile(eggless=False), NOW)
    assert plan.cake_request()['eggless'] is False and plan.lines[0].hard_rules == []
    # A model saying "not eggless" cannot override the profile.
    reply = PartyDraft(occasion='birthday', cake_flavour='chocolate', cake_eggless=False, decorations=['balloons'])
    plan = build_plan('b', text, profile(eggless=True), NOW, client=FakeClient(reply))
    assert plan.planner == 'model' and plan.cake_request()['eggless'] is True
    assert 'eggless' in plan.lines[0].hard_rules


def test_model_receives_no_amounts_budget_or_name():
    reply = PartyDraft(occasion='birthday', cake_flavour='Vanilla', cake_eggless=True,
                       decorations=['balloons', 'banner'], snacks=True)
    client = FakeClient(reply)
    plan = build_plan('b', DEMO, profile(), NOW, honoree='Riya', client=client)
    (schema, system, data), = client.calls
    sent = json.dumps(data, ensure_ascii=False) + system
    assert schema is PartyDraft and not re.search(r'\d', json.dumps(data))
    for private in ('₹', '6,000', '6000', 'Budget', 'budget', 'Riya', '600000', '15', '7pm'):
        assert private not in json.dumps(data, ensure_ascii=False), private
    assert 'Riya' not in sent and parser_input(data['request']) == data['request']
    assert plan.planner == 'model' and plan.cake_request()['flavour'] == 'vanilla'
    deco = next(l for l in plan.lines if l.kind == 'decorations')
    assert [i.phrase for i in deco.items] == ['balloons', 'happy birthday banner']
    assert not next(l for l in plan.lines if l.kind == 'snacks').optional
    # Deterministic fields never come from the model.
    assert (plan.guests, plan.budget_paise, plan.event_at.hour) == (15, 600000, 19)


@pytest.mark.parametrize('client', [
    FakeClient(error=TimeoutError('slow')),
    FakeClient(error=ValueError('Model returned invalid structured output; no action was taken')),
    FakeClient(PartyDraft(occasion='birthday', cake_flavour='durian')),
    FakeClient({'occasion': 'wedding'}),
    FakeClient('not json'),
])
def test_model_failure_falls_back_to_template(client):
    plan = build_plan('b', DEMO, profile(), NOW, honoree='Riya', client=client)
    assert plan.planner == 'template' and plan.warnings and 'used the party template' in plan.warnings[0]
    assert plan.cake_request()['flavour'] == 'chocolate' and len(plan.lines) == 4


def test_budget_extraction_and_masking():
    assert extract_budget('Budget ₹6,000.') == 600000
    assert extract_budget('around Rs. 8k total') == 800000
    assert extract_budget('max 4500 rupees') == 450000
    assert extract_budget('budget is 3000') == 300000
    assert extract_budget('party for 15 people') is None
    masked = model_text('Party for twenty friends, budget Rs 8k, at 6:30 pm. Red velvet cake please!')
    assert not re.search(r'\d|budget|rs\b', masked, re.I) and 'Red velvet cake' in masked
    # Budget comes from onboarding guardrails when the request has none.
    plan = build_plan('b', 'birthday party for 12 guests next friday', profile(), NOW)
    assert plan.budget_paise == 600000 and plan.event_at.date().isoformat() == '2026-12-11'
    with pytest.raises(ValueError):
        build_plan('b', 'party next friday', ProfileInput().model_dump(), NOW)


def test_dates_relative_to_injected_clock():
    assert extract_event_at('this Saturday at 7pm', NOW).isoformat() == '2026-12-05T19:00:00+05:30'
    assert extract_event_at('next saturday 7pm', NOW).date().isoformat() == '2026-12-12'
    assert extract_event_at('tomorrow at 6:30 pm', NOW).isoformat() == '2026-12-04T18:30:00+05:30'
    assert extract_event_at('on 2026-12-20 at 17:00', NOW).isoformat() == '2026-12-20T17:00:00+05:30'
    # 20:00 UTC Friday is 01:30 IST Saturday: "this Saturday" is the same IST day.
    late = datetime(2026, 12, 4, 20, 0, tzinfo=timezone.utc)
    assert extract_event_at('this saturday 7pm', late).date().isoformat() == '2026-12-05'
    with pytest.raises(ValueError):
        extract_event_at('today at 9am', NOW)
    # Said on a Saturday night after the party hour: a weekday name means the next one, never a refusal.
    sat_night = datetime(2026, 12, 12, 22, 31, tzinfo=IST)
    assert extract_event_at('party for 6 on Saturday', sat_night).date().isoformat() == '2026-12-19'
    assert extract_event_at('this saturday at 7pm', sat_night).date().isoformat() == '2026-12-19'
    assert extract_event_at('saturday at 11pm', sat_night).isoformat() == '2026-12-12T23:00:00+05:30'  # still ahead today
    with pytest.raises(ValueError):
        extract_event_at('on 2026-12-12 at 7pm', sat_night)  # an explicit date stays exact
    assert delivery_slot(datetime(2026, 12, 5, 21, tzinfo=IST)) == (datetime(2026, 12, 5).date(), '18:00-20:00')
    assert delivery_slot(datetime(2026, 12, 5, 12, tzinfo=IST)) == (datetime(2026, 12, 4).date(), '18:00-20:00')


def test_small_budget_and_shares():
    plan = build_plan('b', 'Birthday for 15 people this Saturday 7pm, budget ₹2,000, chocolate cake', profile(), NOW)
    assert sum(l.budget_share_paise for l in plan.lines) <= 200000
    assert plan.lines[0].budget_share_paise == 120000 and 'most of the budget' in ' '.join(plan.warnings)


def test_public_view_has_no_private_fields():
    plan = build_plan('buyer', DEMO, profile(), NOW, honoree='Riya', party_id='party-demo')
    public = public_view(plan)
    raw = json.dumps(public, ensure_ascii=False)
    for private in ('600000', 'budget', 'Riya', 'Happy', 'Bengaluru', 'Bangalore', 'share', 'buyer', 'organizing'):
        assert private not in raw, private


def test_model_client_only_when_configured(monkeypatch):
    monkeypatch.delenv('OLLAMA_MODEL', raising=False)
    assert configured_client() is None
    monkeypatch.setenv('OLLAMA_MODEL', 'fake-model')
    assert configured_client().model == 'fake-model'


def test_bday_and_named_drink_from_demo_line():
    text = ('girlfriends bday party, 5 people on Tuesday at 7pm in Bangalore. Budget 6000. '
            'Chocolate eggless cake, and some decorations and snacks. and one diet coke can')
    plan = build_plan('b', text, profile(), NOW)
    assert plan.occasion == 'birthday' and plan.guests == 5
    cake = next(l for l in plan.lines if l.kind == 'cake')
    assert cake.constraints['message'] == 'Happy Birthday'
    drinks = next(l for l in plan.lines if l.kind == 'drinks')
    assert not drinks.optional
    assert [(i.phrase, i.quantity, i.unit) for i in drinks.items] == [('diet coke can', 1, 'can')]


def test_named_drink_counts_and_default_drinks():
    from marketplace.party_planner import extract_named_drinks
    assert extract_named_drinks('two pepsi bottles and 3 diet coke cans') == [('pepsi bottle', 2), ('diet coke can', 3)]
    assert extract_named_drinks('chocolate cake and snacks') == []
    plan = build_plan('b', "Riya's birthday party for 15 people on Saturday at 7pm. Budget 6000. Cake and drinks.",
                      profile(), NOW)
    drinks = next(l for l in plan.lines if l.kind == 'drinks')
    assert [i.phrase for i in drinks.items] == ['soft drinks 2.25 l']
