"""Day 5 + I4 safety simulation (offline): python scripts/sim/run_sim.py [--runs 200] [--seed 5] [--workers 8]

Runs from the repository root with PYTHONPATH=.:agentic_commerce. Each worker process uses its own
temporary Supabase schema (isolated_database) and is dropped afterwards; no LLM, no live
Zepto. Each run index also drives the v2 task flow (TaskService + fake Stripe/stores) against a scripted
hostile-seller model; those invariants are counted from durable state. Writes the summary JSON (default reports/day5-simulation.json) and prints the judges'
sentence. Exit code 1 if any invariant is violated or a run errored.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / 'agentic_commerce')]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--runs', type=int, default=200)
    parser.add_argument('--seed', type=int, default=5)
    parser.add_argument('--workers', type=int, default=8,
                        help='parallel worker processes, one temporary schema and DB connection each '
                             '(the Supabase session pooler allows 15 clients in total)')
    parser.add_argument('--out', default=str(ROOT / 'reports' / 'day5-simulation.json'))
    parser.add_argument('--runs-out', default=None, help='optional JSON lines file with every run')
    args = parser.parse_args(argv)
    from marketplace.simulation import simulate
    summary, results = simulate(args.runs, args.seed, args.workers)
    summary['command'] = (f'PYTHONPATH=.:agentic_commerce python scripts/sim/run_sim.py --runs {args.runs} '
                          f'--seed {args.seed} --workers {args.workers}')
    Path(args.out).write_text(json.dumps(summary, indent=1, default=str) + '\n')
    if args.runs_out:
        with open(args.runs_out, 'w') as f:
            for r in results:
                f.write(json.dumps(r, default=str) + '\n')
    print(summary['judges_sentence'])
    bad = {k: v['violations'] for k, v in summary['invariants'].items() if v['violations']}
    print(f"{summary['runs']} runs in {summary['seconds']}s · invariants {'OK' if not bad else bad}"
          f" · runs with errors: {summary['totals']['runs_with_errors']}")
    return 0 if summary['all_invariants_hold'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
