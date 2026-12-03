import asyncio
from collections import Counter
import json
import pytest
from commerce.factory import build
from commerce.data_v2 import generate
from commerce.data import EDGE_FIELDS
from commerce.models import Filters, Request, Intent
from commerce.llm import CLMJudge, SmokeJudge
from commerce.react_controller import ScriptedController
from commerce.repair import SeedPatch
from commerce.catalog_expansion import expanded_categories, offers


@pytest.fixture(scope='module')
def root(tmp_path_factory):
    path = tmp_path_factory.mktemp('semantic_v4')
    generate(path / 'data', n_agents=24, n_users=4)
    return path


def test_live_shopper_defaults_without_model_loading(root, monkeypatch):
    from commerce import factory
    from commerce.model_config import SHOPPER_MODEL
    from commerce.search import SmokeEncoder, SmokeReranker
    monkeypatch.setattr(factory, 'SemanticEncoder', lambda device: SmokeEncoder())
    monkeypatch.setattr(factory, 'Reranker', lambda device: SmokeReranker())
    agent = factory.build(root, mode='live', graph_backend='csv')
    assert SHOPPER_MODEL == 'qwen3:1.7b'
    assert agent.parser.agent.model.model_name == SHOPPER_MODEL
    assert agent.controller.agent.model.model_name == SHOPPER_MODEL
    assert agent.parser.name == SHOPPER_MODEL
    assert agent.controller.name == f'{SHOPPER_MODEL}-react'


def test_filter_schema_and_aliases():
    old = Request(query='phone', constraints={'region': 'IN', 'currency': 'INR', 'color': 'blue'})
    assert old.filters == Filters(color='blue')
    assert 'constraints' not in old.model_dump()
    assert not {'region', 'currency'} & Filters.model_fields.keys()
    assert Intent(raw_constraints={'brand': 'Apple'}).raw_filters.brand == 'Apple'
    with pytest.raises(ValueError, match='Conflicting'):
        Request(query='phone', constraints={'color': 'blue'}, filters={'color': 'red'})
    for field, value in [('region', 'US'), ('currency', 'USD')]:
        with pytest.raises(ValueError): Filters(**{field: value})


def test_iphone_family_leaves_unspecified_filters_open(root):
    agent = build(root, mode='smoke')
    result = asyncio.run(agent.run(Request(query='iPhone refurbished', top_k=10)))
    assert result.results
    assert result.seed.filters.model is None
    assert result.seed.filters.color is None
    assert result.seed.filters.max_price is None
    assert result.seed.filters.product_family == 'iPhone'
    assert all(r.brand == 'Apple' and r.condition == 'refurbished' and r.region == 'IN' for r in result.results)
    assert len({r.model for r in result.results}) > 1
    assert len({r.color for r in result.results}) > 1
    assert len({r.price for r in result.results}) > 1
    empty = asyncio.run(agent.run(Request(query='iPhone refurbished', filters=Filters(color='purple'))))
    assert empty.status == 'no_match'


def test_unknown_taxonomy_searches_existing_inventory(root):
    agent = build(root, mode='smoke')
    result = asyncio.run(agent.run(Request(query='silicone pans for baking cakes')))
    assert result.seed.category is None
    assert result.seed.search_text == 'silicone pans for baking cakes'
    assert result.results and result.results[0].subcategory == 'silicone_cake_pans'
    assert any(e.get('tool') == 'semantic_search' for e in result.trace)


class LowJudge(SmokeJudge):
    async def judge(self, state, questions):
        return {k: .2 if state.get('field') == 'search_text' else .99 for k in questions}


class RepairController(ScriptedController):
    async def repair(self, tools):
        return SeedPatch(changes={'search_text': f'Apple iPhone refurbished mobile handset {tools.state.seed_repairs}',
            'filters.color': 'purple', 'filters.max_price': 1., 'category_id': 'baking/silicone_cake_pans'})


def test_gate_a_caps_repairs_and_only_changes_flagged_fields(root):
    agent = build(root, mode='smoke', controller=RepairController())
    agent.judge = LowJudge()
    result = asyncio.run(agent.run(Request(query='iPhone refurbished', filters=Filters(color='white'))))
    assert agent.last_state.seed_repairs == 2
    assert len([e for e in result.trace if e['stage'] == 'gate_a']) == 3
    assert result.seed.filters.color == 'white' and result.seed.filters.max_price is None
    assert result.seed.subcategory == 'smartphones'
    assert result.status == 'low_confidence' and result.results
    assert agent.last_state.seed_hash


def test_repair_success_and_no_change_stop(root):
    class RecoveredJudge(LowJudge):
        async def judge(self, state, questions):
            if state.get('field') == 'search_text' and 'handset' in state['value']:
                return {k: .99 for k in questions}
            return await super().judge(state, questions)
    agent = build(root, mode='smoke', controller=RepairController())
    agent.judge = RecoveredJudge()
    result = asyncio.run(agent.run(Request(query='iPhone refurbished')))
    assert result.results and agent.last_state.seed_repairs == 1
    agent.controller = ScriptedController()
    agent.judge = LowJudge()
    asyncio.run(agent.run(Request(query='iPhone refurbished')))
    assert agent.last_state.seed_repairs == 1 and agent.last_state.repair_stopped


def test_classifier_outage_does_not_repair(root):
    class BrokenJudge:
        async def judge(self, *_): raise TimeoutError('offline')
    agent = build(root, mode='smoke', controller=RepairController())
    agent.judge = BrokenJudge()
    result = asyncio.run(agent.run(Request(query='iPhone refurbished')))
    assert result.results and result.status == 'low_confidence'
    assert agent.last_state.seed_repairs == 0
    assert agent.last_state.gate_a.field_scores == {}
    assert result.results[0].score_components['classifier_relevance'] is None


@pytest.mark.parametrize('value', [True, '0.9', -1, 2, float('nan'), None])
def test_clm_strict_scores(value):
    judge = CLMJudge(transport=lambda *_: {'answers': {'supported': {'noul': value}}})
    with pytest.raises(ValueError): asyncio.run(judge.judge({}, {'supported': 'Supported?'}))


def test_clm_wire_contract():
    seen = []
    def transport(url, payload):
        seen.append((url, payload))
        return {'answers': {'supported': {'noul': .8}}}
    judge = CLMJudge(transport=transport)
    assert asyncio.run(judge.judge({'field': 'brand'}, {'supported': 'Supported?'})) == {'supported': .8}
    assert seen[0][0] == 'http://127.0.0.1:8700/v1/systemone'
    assert seen[0][1]['model'] == 'clm-latest'
    assert 'keep_alive' not in seen[0][1]


def test_expansion_counts_integrity_and_determinism(root):
    taxonomy = expanded_categories()
    assert sum(map(len, taxonomy.values())) == 1000
    rows = list(offers())
    assert rows == list(offers()) and len(rows) == 10000
    assert len({r['id'] for r in rows}) == 10000
    assert set(Counter(r['category_id'] for r in rows).values()) == {10}
    agent = build(root, mode='smoke')
    graph = agent.graph.base
    assert len(agent.taxonomy.leaves) == 1062
    assert len(graph.nodes['Product']) == 10000 + 24 * 3
    for kind, (start, end, _) in EDGE_FIELDS.items():
        assert all(e['start'] in graph.nodes[start] and e['end'] in graph.nodes[end] for e in graph.edges[kind])
