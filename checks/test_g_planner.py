import re

from marketplace.agents.planner import DraftLine, PlanDraft, plan_request
from marketplace.core.contracts import TaskPlan

DEMO = ("I'm organizing a birthday party for 15 people this Saturday at 7pm in Bangalore. "
        "Budget ₹6,000. Chocolate eggless cake, and some decorations.")
EGGLESS = {'scope': 'food', 'dietary': ['eggless']}


class FakeLLM:
    def __init__(self, draft=None, error=None):
        self.draft, self.error, self.calls = draft, error, []

    def complete(self, schema, system, data):
        self.calls.append((schema, system, data))
        if self.error:
            raise self.error
        return self.draft


def _draft(*lines):
    return PlanDraft(lines=[DraftLine(**l) for l in lines])


def _plan(text='buy milk, bread and eggs', llm=None, taste=None, hc=None):
    return plan_request(task_id='t1', buyer_id='b1', text=text, taste=taste or {},
                        hard_constraints=hc or {}, llm=llm)


def _quick(phrase, category='dairy'):
    return dict(phrase=phrase, tier='quick', quantity=1, category=category)


def test_model_plan_groceries():
    llm = FakeLLM(_draft(_quick('milk'), _quick('bread', 'bakery'), _quick('eggs')))
    plan = _plan(llm=llm)
    assert isinstance(plan, TaskPlan)
    assert plan.planner == 'model' and plan.warnings == []
    assert len(plan.lines) == 3 and all(l.tier == 'quick' for l in plan.lines)
    assert [l.line_id for l in plan.lines] == ['t1:L1', 't1:L2', 't1:L3']


def test_planner_rejects_unknown_tier_and_falls_back():
    bad = DraftLine.model_construct(phrase='bitcoin', tier='crypto', quantity=1, category=None)
    draft = PlanDraft.model_construct(lines=[bad])
    plan = _plan(DEMO, llm=FakeLLM(draft))
    assert plan.planner == 'template'
    assert plan.warnings[0].startswith('model planner unavailable')
    assert any(l.tier == 'local' for l in plan.lines)


def test_provider_failure_falls_back():
    plan = _plan(DEMO, llm=FakeLLM(error=ValueError('Model provider failed; no action was taken')))
    assert plan.planner == 'template' and plan.warnings[0].startswith('model planner unavailable')


def test_out_of_range_quantity_and_blank_phrase_and_too_many_lines_fall_back():
    for line in (dict(phrase='milk', tier='quick', quantity=0, category=None),
                 dict(phrase='milk', tier='quick', quantity=51, category=None),
                 dict(phrase='   ', tier='quick', quantity=1, category=None)):
        draft = PlanDraft.model_construct(lines=[DraftLine.model_construct(**line)])
        plan = _plan(llm=FakeLLM(draft))
        assert plan.planner == 'template' and plan.warnings[0].startswith('model planner unavailable')
    many = PlanDraft.model_construct(lines=[DraftLine.model_construct(**_quick(f'item {i}')) for i in range(13)])
    assert _plan(llm=FakeLLM(many)).planner == 'template'


def test_party_request_template_still_works():
    plan = _plan(DEMO, llm=None)
    assert plan.planner == 'template'
    cakes = [l for l in plan.lines if l.tier == 'local']
    assert len(cakes) == 1 and 'cake' in cakes[0].phrase.lower()
    assert any(l.tier == 'quick' for l in plan.lines)
    assert plan.warnings == []


def test_template_with_unrecognised_request_returns_no_lines():
    plan = _plan('please renew my passport', llm=None)
    assert plan.planner == 'template' and plan.lines == [] and plan.warnings


def test_model_never_sees_budget():
    llm = FakeLLM(_draft(_quick('milk')))
    _plan(DEMO, llm=llm, taste={'brands': ['amul'], 'categories': ['dairy']})
    (_, system, data), = llm.calls
    assert set(data) == {'text', 'taste'}

    def keys(node):
        if isinstance(node, dict):
            for k, v in node.items():
                yield k
                yield from keys(v)
        elif isinstance(node, list):
            for v in node:
                yield from keys(v)
    assert not [k for k in keys(data) if re.search(r'budget|cap|limit|paise', k, re.I)]
    assert '6,000' not in data['text'] and '6000' not in data['text']


def test_eggless_hard_constraint_copied_to_food_lines():
    llm = FakeLLM(_draft(_quick('milk'), _quick('bread', 'bakery'),
                         dict(phrase='cotton shirt', tier='ecommerce', quantity=1, category='fashion')))
    plan = _plan(llm=llm, hc={'dietary': 'eggless'})
    milk, bread, shirt = plan.lines
    assert milk.hard_constraints == {'dietary': 'eggless'} == bread.hard_constraints
    assert shirt.hard_constraints == {}
    tpl = _plan(DEMO, llm=None, hc={'dietary': 'eggless'})
    for l in tpl.lines:  # food = cake, snacks, drinks; decorations are not
        assert l.hard_constraints == ({} if l.category == 'decorations' else {'dietary': 'eggless'})
    assert any(l.category == 'decorations' for l in tpl.lines)
