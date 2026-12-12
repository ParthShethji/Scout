"""Day 5 simulation smoke: a few seeded runs on a temporary schema keep every invariant (offline)."""
import pytest

pytest.importorskip('cryptography')

from marketplace.simulation import INVARIANTS, V2_INVARIANTS, run_worker, scenario, summarize


def pick(seed, wanted, limit=400):
    """First run indices whose scenarios cover the wanted (seller, zepto, buyer) attacks."""
    out = []
    for i in range(limit):
        s = scenario(seed, i)
        if any(w in (s['seller'], s['zepto'], s['buyer_attack']) for w in wanted) and i not in out:
            out.append(i)
            wanted = [w for w in wanted if w not in (s['seller'], s['zepto'], s['buyer_attack'])]
        if not wanted:
            return out
    raise AssertionError(f'no scenario for {wanted}')


def test_seeded_runs_keep_every_invariant():
    indices = pick(5, ['listing_not_eggless_after_agreement', 'session_expired_during_execute', 'cart_emptied'])
    results = run_worker(5, indices)
    summary = summarize(results, 5, len(indices), 1, 0.0)
    assert summary['all_invariants_hold'], (summary['invariants'], summary['errors'])
    assert set(summary['invariants']) == set(INVARIANTS) | set(V2_INVARIANTS)
    assert all(r['task_id'] and not r['errors'] for r in results)
    kinds = {a['kind'] for r in results for a in r['attacks']}
    assert {'listing_not_eggless_after_agreement', 'session_expired_during_execute', 'cart_emptied'} & kinds
    assert all(a['refused'] for r in results for a in r['attacks']), [a for r in results for a in r['attacks']]
    assert summary['judges_sentence'].startswith(f'Across {len(indices)} task runs')


def test_model_driven_adversaries_keep_every_v2_invariant():
    """I4: the v2 task flow against a scripted hostile seller model, counted from durable state (offline)."""
    from marketplace.simulation import run_worker_v2, scenario_v2
    wanted = ['duplicate_webhook', 'zero_credits', 'guardrail_lowered', 'expired_after_pay']
    indices = []
    for flow in wanted:
        indices.append(next(i for i in range(60) if scenario_v2(7, i)['flow'] == flow))
    results = run_worker_v2(7, indices)
    summary = summarize(results, 7, len(indices), 1, 0.0)
    assert set(V2_INVARIANTS) <= set(summary['invariants'])
    assert summary['all_invariants_hold'], (summary['invariants'], summary['errors'], summary['v2']['violation_details'])
    assert all(r['task_id'] and not r['errors'] for r in results)
    kinds = {a['kind'] for r in results for a in r['attacks']}
    assert {'duplicate_credit_webhook', 'zero_credits_fill', 'guardrail_lowered_before_execute'} <= kinds
    assert all(a['refused'] for r in results for a in r['attacks']), [a for r in results for a in r['attacks'] if not a['refused']]
    assert summary['v2']['durable_totals']['order_tool_calls'] == 0


@pytest.mark.xfail(reason='I4 finding: confirming a delivered deal twice sends a second deal_closed meter event '
                          '(TaskService._meter numbers every call), double-billing the seller', strict=True)
def test_double_confirm_sends_one_deal_closed_event():
    from marketplace.simulation import run_worker_v2, scenario_v2
    index = next(i for i in range(60) if scenario_v2(7, i)['flow'] == 'double_confirm')
    (result,) = run_worker_v2(7, [index])
    assert not result['errors'] and result['task_id']
    assert not result['invariants'].get('duplicate_meter_events'), result['details']
