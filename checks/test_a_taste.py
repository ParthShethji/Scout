"""A4: per-category taste profile built from onboarding, confirmed suggestions and explicit signals."""
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from marketplace.auth import CurrentUser, current_user
from marketplace.core.contracts import CartItem, PlanLine, TasteSuggestion
from marketplace.db import isolated_database, loads
from marketplace.onboarding import OnboardingService, TasteEntry, TasteProfile, hard_constraints, apply_step
from marketplace.taste_store import (MAX_RECENT, MAX_SIGNAL_COUNT, apply_confirmed, confirm_suggestions,
                                     load_taste, record_signal, taste_for_line, taste_router)

NOW = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
MONEY = ('budget', 'cap', 'limit', 'paise', 'price', 'spend', 'max', 'floor')


@pytest.fixture(scope='module')
def db():
    with isolated_database() as database:
        yield database


@pytest.fixture
def world(db):
    svc = OnboardingService(db, lambda: NOW, connections=lambda o: {})
    buyer = svc.create(f'buyer-a4-{uuid4().hex[:10]}')['buyer_id']
    return svc, buyer


def line(category='cake', **kw):
    return PlanLine(line_id='l1', phrase='a cake', tier='local', quantity=1, category=category, **kw)


def item(title='Acme Truffle Cake', price=65000):
    return CartItem(provider='zepto', product_id='p1', variant_id=None, title=title,
                    unit_price_paise=price, quantity=1, merchant='m')


def signal(db, buyer, kind, title='Acme Truffle Cake', category='cake'):
    with db.tx() as c:
        record_signal(c, buyer, kind=kind, item=item(title), line=line(category), now=NOW)


def keys(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield str(k)
            yield from keys(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from keys(v)


def test_signals_aggregate_into_preferences(db, world):
    _, buyer = world
    signal(db, buyer, 'accepted')
    with db.tx() as c:  # one signal is evidence, not yet a saved preference
        assert not [e for e in load_taste(c, buyer).entries if e.kind == 'likes_brand']
    signal(db, buyer, 'accepted')
    with db.tx() as c:
        liked = [e for e in load_taste(c, buyer).entries if e.kind == 'likes_brand']
    assert [(e.category, e.value, e.source) for e in liked] == [('cake', 'acme', 'purchase')]
    assert 0 < liked[0].confidence <= 1


def test_rejected_brand_stops_being_preferred(db, world):
    _, buyer = world
    signal(db, buyer, 'accepted'); signal(db, buyer, 'accepted')
    signal(db, buyer, 'rejected')
    with db.tx() as c:
        entries = load_taste(c, buyer).entries
    assert not [e for e in entries if e.kind == 'likes_brand' and e.value == 'acme']
    assert not [e for e in entries if e.kind == 'avoids_brand']  # one rejection is not an avoid


def test_signal_needs_confirmation_before_saved(world):
    svc, buyer = world
    sug = TasteSuggestion(category='cake', kind='likes_brand', value='Acme', evidence='x')
    empty = TasteProfile(entries=[])
    assert not empty.entries
    saved = apply_confirmed(empty, [sug])
    assert [(e.kind, e.value, e.source) for e in saved.entries] == [('likes_brand', 'acme', 'onboarding')]
    assert not empty.entries  # pure
    with svc.db.tx() as c:
        assert not load_taste(c, buyer).entries  # nothing stored until confirmed
        confirm_suggestions(c, buyer, [sug], now=NOW)
        assert [e.value for e in load_taste(c, buyer).entries] == ['acme']


def test_taste_for_line_scoped_to_category():
    p = TasteProfile(entries=[
        TasteEntry(category='cake', kind='likes_brand', value='acme', confidence=.8, source='purchase'),
        TasteEntry(category='cakes', kind='likes_flavour', value='chocolate', confidence=1, source='onboarding'),
        TasteEntry(category='snacks', kind='avoids_brand', value='bolt', confidence=1, source='rejection'),
        TasteEntry(category='snacks', kind='size', value='large', confidence=1, source='onboarding')])
    cake = taste_for_line(p, line('cake'))
    assert cake['brands_liked'] == ['acme'] and cake['flavours'] == ['chocolate']
    assert 'brands_avoided' not in cake or cake['brands_avoided'] == []
    assert 'size' not in cake
    snack = taste_for_line(p, line('snack'))
    assert snack['brands_avoided'] == ['bolt'] and snack['size'] == 'large' and not snack.get('brands_liked')


def test_old_party_taste_migrates(world):
    svc, buyer = world
    svc.save_step(buyer, 'taste', {'favourite_flavours': ['chocolate'], 'preferred_brands': ['Acme'],
                                   'avoid_items': ['Bolt'], 'price_sensitivity': 'value'})
    with svc.db.tx() as c:
        entries = load_taste(c, buyer).entries
    flav = [e for e in entries if e.kind == 'likes_flavour']
    assert [(e.category, e.value, e.source) for e in flav] == [('cakes', 'chocolate', 'onboarding')]
    assert taste_for_line(load_taste_of(svc, buyer), line('cake'))['flavours'] == ['chocolate']
    assert any(e.kind == 'likes_brand' and e.value == 'acme' for e in entries)
    assert any(e.kind == 'avoids_brand' and e.value == 'bolt' for e in entries)
    assert any(e.kind == 'price_sensitivity' and e.value == 'value' for e in entries)


def load_taste_of(svc, buyer):
    with svc.db.tx() as c:
        return load_taste(c, buyer)


def test_dietary_entry_becomes_hard_constraint(world):
    svc, buyer = world
    sug = TasteSuggestion(category='cake', kind='dietary', value='Eggless', evidence='no eggs')
    with svc.db.tx() as c:
        confirm_suggestions(c, buyer, [sug], now=NOW)
        profile = loads(c.one('SELECT taste_profile FROM buyer_agents WHERE buyer_id=?', (buyer,))['taste_profile'])
        taste = load_taste(c, buyer)
    assert hard_constraints(profile)['dietary'] == ['eggless']
    assert any(e.kind == 'dietary' and e.value == 'eggless' for e in taste.entries)
    with svc.db.tx() as c, pytest.raises(ValueError):
        confirm_suggestions(c, buyer, [TasteSuggestion(category='cake', kind='dietary', value='rm -rf', evidence='x')], now=NOW)


def test_onboarding_dietary_always_present_on_any_line(world):
    svc, buyer = world
    svc.save_step(buyer, 'about_you', {'name': 'Asha', 'city': 'Bengaluru',
                                       'dietary': {'vegetarian': True, 'allergies': ['peanut']}})
    out = taste_for_line(load_taste_of(svc, buyer), line('electronics'))
    assert out['dietary'] == ['vegetarian'] and out['allergens'] == ['peanut']
    assert taste_for_line(load_taste_of(svc, buyer), line(None))['dietary'] == ['vegetarian']


def test_taste_for_line_has_no_money_keys_at_any_depth(db, world):
    svc, buyer = world
    svc.save_step(buyer, 'taste', {'price_sensitivity': 'premium', 'favourite_flavours': ['mango']})
    signal(db, buyer, 'accepted', 'Acme Cake'); signal(db, buyer, 'accepted', 'Acme Cake')
    out = taste_for_line(load_taste_of(svc, buyer), line('cake', preferences=['x']))
    assert out['sensitivity'] == 'premium'
    bad = [k for k in keys(out) if any(m in k.lower() for m in MONEY)]
    assert not bad, bad
    assert '65000' not in str(out)


def test_signals_are_bounded_and_text_is_inert(db, world):
    _, buyer = world
    for _ in range(MAX_SIGNAL_COUNT + 15):
        signal(db, buyer, 'accepted')
    nasty = '../../__proto__; DROP TABLE x ' + 'z' * 500
    signal(db, buyer, 'rejected', title=nasty)
    with db.tx() as c:
        raw = loads(c.one('SELECT taste_profile FROM buyer_agents WHERE buyer_id=?', (buyer,))['taste_profile'])
    recs = raw['taste_signals']
    acme = [r for r in recs if r['value'] == 'acme'][0]
    assert acme['counts']['accepted'] == MAX_SIGNAL_COUNT and len(acme['recent']) <= MAX_RECENT
    assert all(len(r['value']) <= 40 and len(r['category']) <= 40 for r in recs)
    assert isinstance(recs, list)  # user text lives in values, never as a key path


def test_taste_routes_owner_only(db):
    svc = OnboardingService(db, lambda: NOW, connections=lambda o: {})
    me = CurrentUser(id=f'buyer-a4-{uuid4().hex[:10]}', email='me@example.test')
    other = CurrentUser(id=f'buyer-a4-{uuid4().hex[:10]}', email='o@example.test')
    svc.create(me.id); svc.create(other.id)
    app = FastAPI()
    app.include_router(taste_router(db, lambda: NOW))
    app.dependency_overrides[current_user] = lambda: me
    client = TestClient(app)
    body = {'kind': 'accepted', 'item': item().model_dump(), 'line': line().model_dump()}
    assert client.get(f'/api/taste/{other.id}').status_code == 403
    assert client.post(f'/api/taste/{other.id}/signals', json=body).status_code == 403
    assert client.post(f'/api/taste/{me.id}/signals', json=body).status_code == 201
    assert client.post(f'/api/taste/{me.id}/signals', json={**body, 'kind': 'bogus'}).status_code == 422
    got = client.get(f'/api/taste/{me.id}')
    assert got.status_code == 200 and got.json()['entries'] == []
    assert client.get(f'/api/taste/{me.id}/line', params={'category': 'cake'}).status_code == 200


def test_single_reject_does_not_avoid(db, world):
    _, buyer = world
    signal(db, buyer, 'rejected', 'Fresh Milk 1L')
    with db.tx() as c:
        assert not [e for e in load_taste(c, buyer).entries if e.kind == 'avoids_brand']


def test_two_rejects_avoid(db, world):
    _, buyer = world
    signal(db, buyer, 'rejected', 'Acme Milk'); signal(db, buyer, 'rejected', 'Acme Curd')
    with db.tx() as c:
        av = [e for e in load_taste(c, buyer).entries if e.kind == 'avoids_brand']
    assert [(e.value, e.source) for e in av] == [('acme', 'rejection')]


def test_stopword_first_word_skipped(db, world):
    _, buyer = world
    signal(db, buyer, 'rejected', 'The Organic Amul Butter'); signal(db, buyer, 'rejected', 'Fresh Amul Milk')
    signal(db, buyer, 'accepted', 'Pack of'); signal(db, buyer, 'rejected', 'Pack of')
    with db.tx() as c:
        raw = loads(c.one('SELECT taste_profile FROM buyer_agents WHERE buyer_id=?', (buyer,))['taste_profile'])
        av = [e.value for e in load_taste(c, buyer).entries if e.kind == 'avoids_brand']
    assert {r['value'] for r in raw['taste_signals']} == {'amul'}  # no stopword brands, empty titles skipped
    assert av == ['amul']


def test_onboarding_values_are_cleaned_and_unicode_kept(world):
    svc, buyer = world
    svc.save_step(buyer, 'taste', {'preferred_brands': ['Nestlé'], 'favourite_flavours': ['choc<script>']})
    with svc.db.tx() as c:
        vals = {e.value for e in load_taste(c, buyer).entries}
    assert 'nestlé' in vals and 'chocscript' in vals


def test_hindi_text_preserved():
    from marketplace.onboarding import clean_taste_text as clean
    assert clean('हिंदी') == 'हिंदी'
    assert clean('a​b') == 'ab' and clean('a\x00b') == 'ab'


def test_newline_becomes_space():
    from marketplace.onboarding import clean_taste_text as clean
    assert clean('a\nb\tc') == 'a b c'
