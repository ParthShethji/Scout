"""Offline acceptance tests: no application database, credentials, or model weights."""
import asyncio
import hashlib
import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from commerce.discovery import Coordinator, LineRequest
from commerce.discovery.contracts import DiscoveryOffer, SourcePolicy, now
from commerce.discovery.eligibility import evaluate
from commerce.discovery.interpretation import interpret_request, redact_finances, sanitize_line
from commerce.discovery.providers import FixtureProvider, ProviderError, UnavailableProvider, demo_providers
from marketplace.basket_api import create_app
from marketplace.basket_auth import TokenOwners
from marketplace.basket_repository import MemoryBasketRepository
from marketplace.basket_service import BasketService, Conflict


def run(coroutine):
    return asyncio.run(coroutine)


def service(providers=None):
    return BasketService(MemoryBasketRepository(), Coordinator(providers or demo_providers()))


def add(s, **kwargs):
    request = LineRequest(text='milk', location='Mumbai', **kwargs)
    return s.add('alice', 'add', 0, [request])['line_ids'][0]


def discovered(s, **kwargs):
    line_id = add(s, **kwargs)
    s.start('alice', 'search', 1, [line_id])
    run(s.run_pending('alice'))
    return line_id, s.read('alice')['lines'][line_id]


def test_mixed_lines_stop_independently_and_make_no_model_calls():
    providers = demo_providers()
    coordinator = Coordinator(providers)
    async def execute():
        return await asyncio.gather(*(coordinator.discover('alice', LineRequest(text=text, location='Mumbai'))
                                     for text in ['milk', 'bread', 'refurbished iPhone']))
    results = run(execute())
    assert [r.status for r in results] == ['matched'] * 3
    assert [a.tier for a in results[0].attempts] == ['quick_commerce']
    assert [a.tier for a in results[2].attempts] == ['quick_commerce', 'ecommerce', 'p2p']
    assert len(providers[1].calls) == 1
    assert all(not any(r.model_calls.values()) for r in results)
    assert [a.stage for a in results[0].assessments] == ['interpretation', 'retrieval', 'matching', 'eligibility', 'ranking']


def test_source_restriction_and_comparison():
    providers = demo_providers()
    coordinator = Coordinator(providers)
    request = LineRequest(text='milk', location='Mumbai', sources=SourcePolicy(tiers=['p2p']))
    result = run(coordinator.discover('alice', request))
    assert result.status == 'no_match' and not providers[0].calls
    result = run(coordinator.discover('alice', LineRequest(text='milk', location='Mumbai'), compare=True))
    assert result.status == 'matched' and len(result.attempts) == 3


def test_unavailable_coverage_is_incomplete_not_no_match():
    coordinator = Coordinator([UnavailableProvider('zepto', 'quick_commerce', 'authentication_required')])
    result = run(coordinator.discover('alice', LineRequest(text='milk', location='Mumbai')))
    assert result.status == 'incomplete'
    assert result.attempts[0].calls == 1


def test_transient_retry_is_bounded_and_does_not_retry_auth():
    class Flaky(UnavailableProvider):
        def __init__(self):
            super().__init__('test', 'quick_commerce')
            self.calls = 0
        async def search(self, owner, request):
            self.calls += 1
            raise ProviderError('rate_limited', transient=True)
    provider = Flaky()
    result = run(Coordinator([provider]).discover('alice', LineRequest(text='milk')))
    assert provider.calls == 2 and result.status == 'incomplete'


def offer(**changes):
    data = dict(provider_id='p', tier='quick_commerce', product_id='milk', title='milk',
                available_quantity=2, unit_price_paise=3000, group_fee_paise=0,
                serviceable=True, location='Mumbai', expires_at=now() + timedelta(seconds=60))
    data.update(changes)
    return DiscoveryOffer(**data)


def test_unknown_facts_pack_quantity_and_budget():
    request = LineRequest(text='milk', location='Mumbai', quantity=2, budget_paise=7000)
    assert evaluate(request, offer()).eligibility == 'qualified'
    assert evaluate(request, offer(group_fee_paise=None)).eligibility == 'provisional'
    assert evaluate(request, offer(available_quantity=1)).eligibility == 'rejected'
    assert evaluate(request, offer(group_fee_paise=2000)).checks['affordability'] == 'fail'
    request = LineRequest(text='milk', location='Mumbai', pack_size=1, pack_unit='l')
    assert evaluate(request, offer(pack_size=500, pack_unit='ml')).eligibility == 'rejected'
    assert evaluate(request, offer(pack_size=1000, pack_unit='ml')).eligibility == 'qualified'
    assert evaluate(request, offer(pack_size=None)).eligibility == 'provisional'


def test_idempotency_revision_and_owner_isolation():
    s = service()
    lid = add(s)
    assert s.add('alice', 'add', 0, [LineRequest(text='milk', location='Mumbai')])['line_ids'] == [lid]
    with pytest.raises(Conflict, match='another command'):
        s.add('alice', 'add', 1, [LineRequest(text='bread')])
    with pytest.raises(Conflict, match='revision'):
        s.edit('alice', 'edit', 0, lid, LineRequest(text='bread'))
    assert not s.read('bob')['lines']
    with pytest.raises(KeyError):
        s.edit('bob', 'edit', 0, lid, archive=True)
    s.add('alice', 'new-request', 1, [LineRequest(text='milk')])
    assert len(s.read('alice')['lines']) == 2


def test_edit_during_search_discards_late_results():
    async def execute():
        provider = demo_providers()[0]
        started, release = asyncio.Event(), asyncio.Event()
        search = provider.search
        async def delayed(owner, request):
            started.set()
            await release.wait()
            return await search(owner, request)
        provider.search = delayed
        s = service([provider])
        lid = add(s)
        s.start('alice', 'search', 1, [lid])
        task = asyncio.create_task(s.run_pending('alice'))
        await started.wait()
        s.edit('alice', 'edit', 2, lid, LineRequest(text='bread', location='Mumbai'))
        release.set()
        await task
        line = s.read('alice')['lines'][lid]
        assert line['request']['text'] == 'bread'
        assert line['discovery'] == 'not_started' and not line['candidates']
    run(execute())


def test_concurrent_workers_only_one_claims_operation():
    async def execute():
        providers = demo_providers()
        s = service(providers)
        lid = add(s)
        s.start('alice', 'search', 1, [lid])
        claimed = await asyncio.gather(s.run_pending('alice'), s.run_pending('alice'))
        assert sorted(claimed) == [False, True]
        assert len(providers[0].calls) == 1
    run(execute())


def test_group_fee_not_counted_twice_and_handoff_is_not_order():
    s = service()
    ids = s.add('alice', 'add', 0, [LineRequest(text='milk', location='Mumbai', quantity=2),
                                   LineRequest(text='bread', location='Mumbai')])['line_ids']
    s.start('alice', 'search', 1, ids)
    run(s.run_pending('alice'))
    for lid in ids:
        basket = s.read('alice')
        line = basket['lines'][lid]
        s.select('alice', 'select-' + lid, basket['revision'], lid,
                 [dict(snapshot_id=line['candidates'][0]['offer']['snapshot_id'], quantity=line['request']['quantity'])])
    basket = s.read('alice')
    assert len(basket['groups']) == 1
    group = basket['groups'][0]
    assert group['known_total_paise'] == 2 * 3000 + 4500 + 2000
    result = run(s.handoff('alice', 'handoff', basket['revision'], group['group_id']))
    assert result['status'] == 'handed_off' and result['execution_status'] == 'unknown'
    assert result['limitation']
    assert run(s.handoff('alice', 'handoff', basket['revision'], group['group_id'])) == result


def test_private_budget_never_reaches_providers_or_events():
    s = service()
    lid, line = discovered(s, budget_paise=123456789)
    provider = s.coordinator.providers['demo-groceries']
    raw = json.dumps(provider.calls) + json.dumps(s.read('alice')['events'])
    assert '123456789' not in raw and 'budget_paise' not in raw
    assert 'commands' not in s.read('alice')


def test_financial_redaction_keeps_product_numbers():
    request = sanitize_line(LineRequest(text='iPhone 15 256 GB under INR 50,000', location='Mumbai'))
    assert request.budget_paise == 5000000
    assert 'iPhone 15 256 GB' in request.text and '50,000' not in request.text
    assert sanitize_line(LineRequest(text='2 x 500 ml milk')).text == '2 x 500 ml milk'
    sanitized, _, unresolved = redact_finances('milk; budget fifty thousand rupees')
    assert 'fifty' not in sanitized and unresolved


def test_interpreter_failure_preserves_source_and_requirements_provisionally():
    class Failing:
        async def interpret(self, text):
            assert '9000' not in text
            raise TimeoutError()
    requests, report = run(interpret_request('iPhone 15, budget INR 9000, P2P only', location='Mumbai', interpreter=Failing()))
    assert requests[0].sources.tiers == ['p2p']
    assert 'iPhone 15' in requests[0].text and 'financial_scope' in requests[0].unresolved
    assert report['interpretation'] == 1 and report['warnings']


def test_api_auth_and_polling_use_owner_scoped_resources():
    repo = MemoryBasketRepository()
    auth = TokenOwners({hashlib.sha256(b'alice-token').hexdigest(): 'alice', hashlib.sha256(b'bob-token').hexdigest(): 'bob'})
    app = create_app(repo, demo_providers(), auth=auth, run_worker=False)
    with TestClient(app) as client:
        assert client.get('/api/basket').status_code == 401
        headers = {'Authorization': 'Bearer alice-token', 'Idempotency-Key': 'one'}
        response = client.post('/api/basket/lines', headers=headers,
                               json={'revision': 0, 'lines': [{'text': 'milk', 'location': 'Mumbai'}]})
        assert response.status_code == 201, response.text
        lid = response.json()['line_ids'][0]
        response = client.post('/api/basket/discovery', headers={**headers, 'Idempotency-Key': 'two'},
                               json={'revision': 1, 'line_ids': [lid]})
        assert response.status_code == 202
        oid = response.json()['operation_id']
        run(app.state.basket_service.run_pending('alice'))
        assert client.get('/api/basket/operations/' + oid, headers=headers).json()['status'] == 'completed'
        assert client.get('/api/basket/operations/' + oid, headers={'Authorization': 'Bearer bob-token'}).status_code == 404
        assert client.get('/api/basket', headers={'Authorization': 'Bearer bob-token'}).json()['lines'] == {}


def test_basket_budget_prevents_handoff_overcommit():
    s = service()
    lid, line = discovered(s)
    s.select('alice', 'select', 2, lid, [dict(snapshot_id=line['candidates'][0]['offer']['snapshot_id'], quantity=1)])
    s.set_budget('alice', 'budget', 3, 1)
    basket = s.read('alice')
    assert not basket['groups'][0]['ready']
    with pytest.raises(Conflict, match='budget'):
        run(s.handoff('alice', 'handoff', 4, basket['groups'][0]['group_id']))
    assert not s.read('alice')['handoffs']


def test_cancellation_stops_unsent_later_tiers():
    async def execute():
        providers = demo_providers()
        begin, release = asyncio.Event(), asyncio.Event()
        search = providers[0].search
        async def delayed(owner, request):
            begin.set()
            await release.wait()
            return await search(owner, request)
        providers[0].search = delayed
        s = service(providers)
        lid = s.add('alice', 'add', 0, [LineRequest(text='phone', location='Mumbai')])['line_ids'][0]
        op = s.start('alice', 'search', 1, [lid])['operation_id']
        task = asyncio.create_task(s.run_pending('alice'))
        await begin.wait()
        s.cancel('alice', 'cancel', 2, op)
        release.set()
        await task
        assert not providers[1].calls
        assert s.read('alice')['operations'][op]['status'] == 'cancelled'
    run(execute())


def test_splitting_requires_permission_and_one_shared_line_budget():
    providers = [FixtureProvider('a', 'quick_commerce', [dict(product_id='one', title='milk',
                available_quantity=1, unit_price_paise=4000, group_fee_paise=1000)]),
                FixtureProvider('b', 'quick_commerce', [dict(product_id='two', title='milk',
                available_quantity=1, unit_price_paise=4000, group_fee_paise=1000)])]
    s = service(providers)
    lid, line = discovered(s, quantity=2, allow_split_quantity=True, budget_paise=9000)
    assert len(line['candidates']) == 2
    allocations = [dict(snapshot_id=c['offer']['snapshot_id'], quantity=1) for c in line['candidates']]
    s.select('alice', 'select', 2, lid, allocations)
    assert not any(g['ready'] for g in s.read('alice')['groups'])


def test_two_p2p_lines_keep_separate_group_identities():
    s = service()
    ids = s.add('alice', 'add', 0, [LineRequest(text='iPhone', location='Mumbai') for _ in range(2)])['line_ids']
    s.start('alice', 'search', 1, ids)
    run(s.run_pending('alice'))
    for lid in ids:
        basket = s.read('alice')
        s.select('alice', 'select-' + lid, basket['revision'], lid,
                 [dict(snapshot_id=basket['lines'][lid]['candidates'][0]['offer']['snapshot_id'], quantity=1)])
    assert len(s.read('alice')['groups']) == 2


def test_validation_off_never_constructs_classifier_and_failure_is_unknown():
    from commerce.discovery.validation import OptionalValidation
    class Reviewer:
        async def review(self, candidates):
            return {'request_validator': True}
    def forbidden():
        raise AssertionError('Must not construct classifier')
    result = run(OptionalValidation('off', Reviewer(), forbidden).assess([{'title': 'milk'}]))
    assert result['scores'] is None and result['calls']['classifier_http'] == 0
    class Broken:
        http_calls = 0
        async def validate(self, candidates):
            self.http_calls += 1
            raise ValueError('bad response')
    result = run(OptionalValidation('clm', Reviewer(), Broken).assess([{'title': 'milk'}]))
    assert result['outcome'] == 'unavailable' and result['scores'] is None
    assert result['calls'] == {'ambiguity_review': 1, 'validation_rounds': 1, 'classifier_http': 1}


def test_semantic_matcher_can_match_paraphrase_without_lexical_overlap():
    class Semantic:
        name = 'injected-semantic-test-double'
        async def score(self, request, offers):
            return [.9 for _ in offers]
    s = service([FixtureProvider('a', 'quick_commerce', [dict(product_id='one', title='Milk',
                available_quantity=2, unit_price_paise=3000, group_fee_paise=0)])])
    s.coordinator.matcher = Semantic()
    lid = s.add('alice', 'add', 0, [LineRequest(text='dairy drink', location='Mumbai')])['line_ids'][0]
    s.start('alice', 'search', 1, [lid]); run(s.run_pending('alice'))
    line = s.read('alice')['lines'][lid]
    assert line['discovery'] == 'matched'
    s.select('alice', 'select', 2, lid, [dict(snapshot_id=line['candidates'][0]['offer']['snapshot_id'], quantity=1)])
    assert s.read('alice')['groups'][0]['ready']


def test_natural_interpretation_cannot_invent_hard_filter():
    class Inventing:
        async def interpret(self, text):
            return {'lines': [{'text': 'milk', 'filters': {'brand': 'Invented'}, 'evidence': ['milk']} ]}
    requests, report = run(interpret_request('milk', interpreter=Inventing()))
    assert not requests[0].filters
    assert 'interpretation' in requests[0].unresolved and report['warnings']


def test_handoff_revalidates_price_and_does_not_overwrite_on_conflict():
    s = service()
    lid, line = discovered(s, budget_paise=6000)
    s.select('alice', 'select', 2, lid, [dict(snapshot_id=line['candidates'][0]['offer']['snapshot_id'], quantity=1)])
    s.coordinator.providers['demo-groceries'].products[0]['unit_price_paise'] = 999999
    basket = s.read('alice')
    with pytest.raises(Conflict, match='qualified'):
        run(s.handoff('alice', 'handoff', 3, basket['groups'][0]['group_id']))
    assert not s.read('alice')['handoffs']


def test_api_rejects_spoofed_owner_and_conflicting_idempotency_key():
    auth = TokenOwners({hashlib.sha256(b'token').hexdigest(): 'alice'})
    with TestClient(create_app(MemoryBasketRepository(), demo_providers(), auth=auth, run_worker=False)) as client:
        headers = {'Authorization': 'Bearer token', 'Idempotency-Key': 'one'}
        assert client.post('/api/basket/lines', headers=headers, json={
            'revision': 0, 'owner_id': 'bob', 'lines': [{'text': 'milk'}]}).status_code == 422
        assert client.post('/api/basket/lines', headers=headers, json={
            'revision': 0, 'lines': [{'text': 'milk'}]}).status_code == 201
        assert client.post('/api/basket/lines', headers=headers, json={
            'revision': 1, 'lines': [{'text': 'bread'}]}).status_code == 409


def test_lease_takeover_fences_old_response():
    async def execute():
        provider = demo_providers()[0]
        started, release = asyncio.Event(), asyncio.Event()
        original = provider.search
        async def delayed(owner, request):
            started.set(); await release.wait()
            return await original(owner, request)
        provider.search = delayed
        s = service([provider]); lid = add(s)
        oid = s.start('alice', 'search', 1, [lid])['operation_id']
        task = asyncio.create_task(s.run_pending('alice'))
        await started.wait()
        def takeover(basket):
            basket['operations'][oid]['lease_token'] = 'new-worker'
        s.repository.mutate('alice', takeover)
        release.set(); await task
        assert not s.read('alice')['lines'][lid]['candidates']
    run(execute())


def test_structured_text_preserves_explicit_condition_model_and_exclusions():
    request = sanitize_line(LineRequest(text='refurbished iPhone 15, not Samsung'))
    assert request.filters == {'condition': 'refurbished', 'product_family': 'iPhone', 'model': 'iPhone 15'}
    assert request.excluded_brands == ['Samsung']
    with pytest.raises(ValueError, match='Conflicting'):
        sanitize_line(LineRequest(text='refurbished iPhone', filters={'condition': 'new'}))


def test_measurement_range_is_not_redacted_as_private_money():
    text, amounts, unresolved = redact_finances('laptop under 1 kg')
    assert text == 'laptop under 1 kg' and not amounts
    request = sanitize_line(LineRequest(text=text))
    assert request.budget_paise is None and 'measurement_range' in request.unresolved


def test_failed_command_rolls_back_without_consuming_key():
    s = service(); lid = add(s)
    with pytest.raises(ValueError):
        s.edit('alice', 'edit', 1, lid)
    assert s.read('alice')['revision'] == 1
    s.edit('alice', 'edit', 1, lid, LineRequest(text='bread'))
    assert s.read('alice')['lines'][lid]['request']['text'] == 'bread'
