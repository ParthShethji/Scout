import json

from marketplace.agents.matcher import MatchDraft, match_items
from marketplace.agents.taste import TasteDraft, TasteDraftItem, propose_taste
from marketplace.core.contracts import CartItem, PlanLine


class FakeLLM:
    def __init__(self, draft=None, error=None):
        self.draft, self.error, self.calls = draft, error, []

    def complete(self, schema, system, data):
        self.calls.append((schema, system, data))
        if self.error:
            raise self.error
        return self.draft


def _item(pid, title, price, provider='zepto'):
    return CartItem(provider=provider, product_id=pid, variant_id=None, title=title,
                    unit_price_paise=price, quantity=1, merchant='M')


def _line(hc=None, phrase='milk'):
    return PlanLine(line_id='t:L1', phrase=phrase, tier='quick', quantity=1, hard_constraints=hc or {})


CANDS = [_item('a', 'Amul Milk 500ml', 3000), _item('b', 'Nestle Milk 1l', 2000), _item('c', 'Mother Dairy Milk', 2500)]


def _walk(node):
    if isinstance(node, dict):
        for k, v in node.items():
            yield k
            yield from _walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)


def test_no_llm_cheapest():
    got = match_items(line=_line(), candidates=CANDS, taste={}, llm=None)
    assert got.product_id == 'b' and got.reason


def test_empty_candidates_none():
    assert match_items(line=_line(), candidates=[], taste={}, llm=FakeLLM()) is None


def test_matcher_returns_only_a_candidate():
    llm = FakeLLM(MatchDraft(chosen_id='zepto:INVENTED', reason='best'))
    got = match_items(line=_line(), candidates=CANDS, taste={}, llm=llm)
    assert got.product_id in {c.product_id for c in CANDS} and got.product_id == 'b'


def test_model_choice_used_and_reason_truncated():
    llm = FakeLLM(MatchDraft(chosen_id='zepto:a', reason='x' * 900))
    got = match_items(line=_line(), candidates=CANDS, taste={}, llm=llm)
    assert got.product_id == 'a' and len(got.reason) <= 300


def test_provider_failure_falls_back():
    got = match_items(line=_line(), candidates=CANDS, taste={}, llm=FakeLLM(error=ValueError('down')))
    assert got.product_id == 'b'


def test_matcher_filters_hard_constraint_violations_before_model():
    cands = [_item('e', 'Egg Bread', 1000), _item('f', 'Eggless Bread', 4000), _item('g', 'Brown Bread', 3500)]
    llm = FakeLLM(MatchDraft(chosen_id='zepto:e', reason='cheap'))  # adversarial: picks a removed one
    got = match_items(line=_line({'eggless': 'true'}, 'bread'), candidates=cands, taste={}, llm=llm)
    sent = json.dumps(llm.calls[0][2])
    assert 'Egg Bread' not in sent and 'Eggless Bread' in sent
    assert got.product_id == 'g'  # falls back to cheapest eligible: Egg Bread is not eligible


def test_all_violate_returns_none():
    cands = [_item('e', 'Egg Bread', 1000)]
    assert match_items(line=_line({'eggless': 'true'}), candidates=cands, taste={}, llm=None) is None


def test_avoid_terms_filtered():
    got = match_items(line=_line({'avoid': 'nestle'}), candidates=CANDS, taste={}, llm=None)
    assert got.product_id == 'c'


def test_no_prices_or_budget_keys_sent():
    llm = FakeLLM(MatchDraft(chosen_id='zepto:a', reason='ok'))
    taste = {'likes_brand': ['Amul'], 'budget_paise': 5, 'nested': {'per_item_cap': 9, 'size': 'l'}, 'x': [{'max_price': 1}]}
    match_items(line=_line(), candidates=CANDS, taste=taste, llm=llm)
    data = llm.calls[0][2]
    keys = {str(k).lower() for k in _walk(data)}
    assert not any(w in k for k in keys for w in ('budget', 'cap', 'limit', 'price', 'paise', 'max'))
    assert 'Amul' in json.dumps(data)


def test_taste_from_chat():
    draft = TasteDraft(suggestions=[
        TasteDraftItem(category='diet', kind='dietary', value='vegetarian', evidence="I'm vegetarian"),
        TasteDraftItem(category='dairy', kind='likes_brand', value='Amul', evidence='love Amul'),
        TasteDraftItem(category='dairy', kind='avoids_brand', value='Nestle', evidence='hate Nestle')])
    out = propose_taste(chat=["I'm vegetarian, love Amul, hate Nestle"], signals=[], llm=FakeLLM(draft))
    assert [s.kind for s in out] == ['dietary', 'likes_brand', 'avoids_brand']
    assert all(s.evidence for s in out)


def test_taste_without_llm_returns_empty():
    assert propose_taste(chat=['I love Amul'], signals=[], llm=None) == []


def test_taste_provider_failure_empty():
    assert propose_taste(chat=['hi'], signals=[], llm=FakeLLM(error=ValueError('x'))) == []


def test_invalid_taste_kind_dropped_and_bounds():
    draft = TasteDraft(suggestions=[
        TasteDraftItem(category='dairy', kind='hates_everything', value='x', evidence='e'),
        TasteDraftItem(category='dairy', kind='likes_brand', value='Amul', evidence='e' * 900),
        TasteDraftItem(category='dairy', kind='likes_brand', value='v' * 500, evidence='e'),
        TasteDraftItem(category='dairy', kind='size', value='  ', evidence='e')])
    out = propose_taste(chat=['hello'], signals=[], llm=FakeLLM(draft))
    assert len(out) == 1 and out[0].value == 'Amul' and len(out[0].evidence) <= 300


def test_taste_payload_no_private_keys_or_numbers():
    llm = FakeLLM(TasteDraft(suggestions=[]))
    signals = [{'kind': 'likes_brand', 'value': 'Amul', 'budget_paise': 5, 'deep': {'per_order_cap': 1, 'k': [{'limit': 2}]}}]
    propose_taste(chat=['my budget is 500 rupees. I like Amul'], signals=signals, llm=llm)
    data = llm.calls[0][2]
    keys = {str(k).lower() for k in _walk(data)}
    assert not any(w in k for k in keys for w in ('budget', 'cap', 'limit', 'paise'))
    assert '500' not in json.dumps(data)
