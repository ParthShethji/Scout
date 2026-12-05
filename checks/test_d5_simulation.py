"""Day 5 simulation smoke: a few seeded runs on a temporary schema keep every invariant (offline)."""
import pytest

pytest.importorskip('cryptography')

from marketplace.simulation import INVARIANTS, run_worker, scenario, summarize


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
    assert set(summary['invariants']) == set(INVARIANTS)
    assert all(r['task_id'] and not r['errors'] for r in results)
    kinds = {a['kind'] for r in results for a in r['attacks']}
    assert {'listing_not_eggless_after_agreement', 'session_expired_during_execute', 'cart_emptied'} & kinds
    assert all(a['refused'] for r in results for a in r['attacks']), [a for r in results for a in r['attacks']]
    assert summary['judges_sentence'].startswith(f'Across {len(indices)} task runs')
