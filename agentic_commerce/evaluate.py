"""Small observable evaluation set; prototype thresholds are NOT calibrated."""
import argparse
import asyncio
import json
import time
from pathlib import Path
from commerce.factory import build
from commerce.models import Request, Filters

CASES = [
    {"id": "exact_iphone", "query": "white refurbished iPhone 17 under INR 60000 in India", "expected": "ready"},
    {"id": "headphones", "query": "noise cancelling bluetooth headphones under INR 35000 in India", "expected": "ready"},
    {"id": "impossible_budget", "query": "refurbished iPhone 17 under INR 1", "expected": "no_match"},
    {"id": "unknown_category", "query": "I want to buy a telescope", "expected": "low_confidence"},
    {"id": "expanded_category", "query": "silicone cake pans", "expected": "low_confidence"},
    {"id": "semantic_paraphrase", "query": "silicone pans for baking cakes", "expected": "low_confidence"},
    {"id": "iphone_family", "query": "iPhone refurbished", "expected": "ready"},
    {"id": "unsupported_storage", "query": "iPhone 17 with 512GB storage", "expected": "low_confidence"},
    {"id": "conflicting_brand", "query": "refurbished iPhone 17", "constraints": {"excluded_brands": ["Apple"]}, "expected": "no_match"},
    {"id": "neighbor_model", "query": "refurbished iPhone 17 Pro", "expected": "no_match"},
    {"id": "unsupported_currency", "query": "headphones", "filters": {"currency": "USD"}, "expected": "invalid_request"},
]


async def evaluate(agent):
    rows = []
    for case in CASES:
        start = time.perf_counter()
        try:
            request = Request(query=case["query"], filters=Filters(**case.get("filters", case.get("constraints", {}))))
        except ValueError:
            rows.append(dict(case=case['id'], expected=case['expected'], actual='invalid_request',
                             **{'pass': case['expected'] == 'invalid_request'}, results=0, trace=[]))
            continue
        result = await agent.run(request)
        rows.append({"case": case["id"], "expected": case["expected"], "actual": result.status, "pass": result.status == case["expected"], "latency_seconds": round(time.perf_counter() - start, 3), "results": len(result.results), "trace": result.trace})
    return {"mode": agent.mode, "graph": agent.graph.backend, "cases": len(rows), "passed": sum(r["pass"] for r in rows), "note": "Small synthetic fixture check; not a model accuracy benchmark or calibration set.", "results": rows}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["live", "smoke"], default="smoke")
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    agent = build(root, mode=args.mode)
    try:
        report = asyncio.run(evaluate(agent))
        (root / "outputs" / f"v4_{args.mode}_evaluation.json").write_text(json.dumps(report, indent=2))
        print({k: v for k, v in report.items() if k != "results"})
    finally: agent.graph.close()
