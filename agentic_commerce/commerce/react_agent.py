"""Typed state graph with advisory gates and a single best-effort retrieval phase."""
from __future__ import annotations
from dataclasses import dataclass
from pathlib import Path
import hashlib
import json
import logging
import sys
from uuid import uuid4
from pydantic_graph import BaseNode, End, GraphBuilder, GraphRunContext
from .models import Request, Outcome, Clarification, GateA, UserContext
from .react_state import DiscoveryState
from .graph_tools import GraphTools
from .pipeline import gate_a, context_fit
from .search import product_text
from .confidence import assess_results


@dataclass
class Dependencies:
    runtime: object
    tools: GraphTools
    checkpoint: Path | None = None


def checkpoint(ctx):
    if ctx.deps.checkpoint:
        ctx.deps.checkpoint.parent.mkdir(parents=True, exist_ok=True)
        ctx.deps.checkpoint.write_text(ctx.state.model_dump_json(indent=2))


def finish(ctx, status, message, results=None):
    s = ctx.state
    s.record({"stage": "completion", "status": status, "message": message, "result_count": len(results or [])})
    s.enter("done")
    checkpoint(ctx)
    return End(Outcome(status=status, user_agent_id="ua_" + s.request.user_id,
                       mode=ctx.deps.runtime.mode, message=message, intent=s.intent, seed=s.seed,
                       context=s.context, results=results or [], trace=s.trace, warnings=s.warnings, log_path=s.log_path))


@dataclass
class ParseIntent(BaseNode[DiscoveryState, Dependencies, Outcome]):
    async def run(self, ctx: GraphRunContext[DiscoveryState, Dependencies]) -> Investigate | End[Outcome]:
        s = ctx.state
        s.enter("parse")
        s.intent = await ctx.deps.runtime.parser.parse(s.request.query, [])
        s.record({"stage": "intent", "intent": s.intent.model_dump()})
        if s.intent.intent_type != "product_search":
            return finish(ctx, "no_match", "No product-search intent could be established.")
        for issue in s.intent.unresolved: s.warn("Unresolved requirement: " + issue)
        checkpoint(ctx)
        return Investigate()


@dataclass
class Investigate(BaseNode[DiscoveryState, Dependencies, Outcome]):
    async def run(self, ctx: GraphRunContext[DiscoveryState, Dependencies]) -> ValidateSeed | End[Outcome]:
        s = ctx.state
        s.enter("investigate")
        try:
            decision = await ctx.deps.runtime.controller.run(ctx.deps.tools)
            s.record({"stage": "decision", "phase": s.phase, **decision.model_dump()})
            if decision.action != "seed_ready": s.warn("Investigation incomplete: " + decision.summary)
        except Exception as e:
            s.warn(f"Investigation controller stopped ({type(e).__name__}: {str(e)[:250]}); using available evidence")
        # Do not ask the LLM to keep proposing an already usable seed.
        if s.seed is None:
            s.record({"stage": "fallback", "action": "construct_seed", "reason": "No seed submitted by controller"})
            ctx.deps.tools.propose_seed()
        checkpoint(ctx)
        return ValidateSeed()


@dataclass
class ValidateSeed(BaseNode[DiscoveryState, Dependencies, Outcome]):
    async def run(self, ctx: GraphRunContext[DiscoveryState, Dependencies]) -> RepairSeed | Retrieve | End[Outcome]:
        s = ctx.state
        s.enter("gate_a")
        try: s.gate_a = await gate_a(s.request, s.intent, s.seed, ctx.deps.runtime.judge, on_event=s.record)
        except Exception as e:
            s.gate_a = GateA(passed=False, issues=[f"Classifier unavailable ({type(e).__name__})"])
        s.record({"stage": "gate_a", "attempt": s.seed_repairs, **s.gate_a.model_dump()})
        if any(v < .6 for v in s.gate_a.field_scores.values()) and s.seed_repairs < 2 and not s.repair_stopped:
            return RepairSeed()
        for issue in s.gate_a.issues: s.warn("Gate A unresolved: " + issue)
        s.seed_hash = hashlib.sha256(s.seed.model_dump_json().encode()).hexdigest()
        checkpoint(ctx)
        return Retrieve()


@dataclass
class RepairSeed(BaseNode[DiscoveryState, Dependencies, Outcome]):
    async def run(self, ctx: GraphRunContext[DiscoveryState, Dependencies]) -> ValidateSeed:
        from .repair import apply_patch
        s, runtime = ctx.state, ctx.deps.runtime
        s.enter("repair")
        s.seed_repairs += 1
        before = s.seed.model_dump_json()
        s.seen_seeds.append(before)
        try:
            proposed = await runtime.controller.repair(ctx.deps.tools)
            updated = apply_patch(s, proposed, runtime.taxonomy, runtime.index)
            if updated.model_dump_json() in s.seen_seeds:
                s.repair_stopped = True
            else:
                s.seed = updated
                s.category_id = updated.provenance.get('category_id')
                # A repaired category must never reuse another category's history.
                if s.category_id != json.loads(before)['provenance'].get('category_id'):
                    s.context = UserContext(user_id=s.request.user_id, default_region="IN")
                    s.seed.preferred_attributes = []
                    s.seed.provenance['preferred_attributes'] = {}
        except Exception as e:
            s.repair_stopped = True
            s.warn(f"Seed repair unavailable ({type(e).__name__})")
        s.record({"stage": "seed_repair", "attempt": s.seed_repairs,
                  "changed": before != s.seed.model_dump_json(), "stopped": s.repair_stopped})
        return ValidateSeed()


@dataclass
class Retrieve(BaseNode[DiscoveryState, Dependencies, Outcome]):
    async def run(self, ctx: GraphRunContext[DiscoveryState, Dependencies]) -> ValidateResults | End[Outcome]:
        s = ctx.state
        if s.prepare_only:
            return finish(ctx, "ready", "Seed preparation complete.")
        s.enter("retrieve")
        s.retrieval_round += 1
        ctx.deps.tools.check_locked()
        try:
            decision = await ctx.deps.runtime.controller.run(ctx.deps.tools)
            s.record({"stage": "decision", "phase": s.phase, **decision.model_dump()})
        except Exception as e:
            s.warn(f"Retrieval controller stopped ({type(e).__name__}: {str(e)[:250]}); using available candidates")
        if not s.candidates:
            s.record({"stage": "fallback", "action": "semantic_search", "reason": "No candidates submitted; one deterministic search"})
            ctx.deps.tools.semantic_search(s.seed.search_text or s.request.query, top_k=50)
        checkpoint(ctx)
        if not s.candidates:
            return finish(ctx, "no_match", "No stocked offers satisfy the product, budget, region and other fixed filters. Features were allowed to mismatch.")
        return ValidateResults()


@dataclass
class ValidateResults(BaseNode[DiscoveryState, Dependencies, Outcome]):
    async def run(self, ctx: GraphRunContext[DiscoveryState, Dependencies]) -> End[Outcome]:
        s, r = ctx.state, ctx.deps.runtime
        s.enter("gate_b")
        ctx.deps.tools.check_locked()
        candidates = list(s.candidates.values())
        try:
            scores = r.reranker.score(s.request.query, [product_text(c.model_dump()) for c in candidates])
            if len(scores) != len(candidates): raise RuntimeError("Reranker returned wrong score count")
        except Exception as e:
            s.warn(f"Cross-encoder unavailable ({type(e).__name__}); semantic score is unknown")
            scores = [0.0] * len(candidates)
        for c, score in zip(candidates, scores):
            c.semantic_fit = float(score)
            c.context_fit = context_fit(c, s.context) or 0
        # Prefer feature coverage before applying the expensive classifier to a bounded pool.
        candidates.sort(key=lambda c: (-c.semantic_fit, -len(set(c.attributes) & set(s.seed.attributes)), -c.context_fit, c.price))
        s.gate_b, results = await assess_results(s, r, candidates[:s.request.top_k * 3])
        s.record({"stage": "gate_b", "advisory": True, "attempt": s.retrieval_round, "seed_sha256": s.seed_hash, **s.gate_b.model_dump()})
        for c in results:
            s.record({"stage": "result_score", "product_id": c.product_id, "confidence": c.confidence,
                      "missing_attributes": c.missing_attributes, "warnings": c.warnings, "components": c.score_components})
        checkpoint(ctx)
        if not results: return finish(ctx, "no_match", "No candidates satisfy the fixed filters.")
        status = "low_confidence" if all(c.confidence < .5 for c in results) else "ready"
        return finish(ctx, status, f"Returned {len(results)} best-effort offers. Confidence is a heuristic match score, not a probability; inspect missing features and warnings.", results)


def make_state_graph():
    g = GraphBuilder(state_type=DiscoveryState, deps_type=Dependencies, input_type=ParseIntent, output_type=Outcome)
    g.add(g.edge_from(g.start_node).to(ParseIntent))
    for node in [ParseIntent, Investigate, ValidateSeed, RepairSeed, Retrieve, ValidateResults]: g.add(g.node(node))
    return g.build()


class ReActUserAgent:
    def __init__(self, graph, index, parser, judge, reranker, taxonomy, controller, mode="live", checkpoint_dir=None, tools_factory=GraphTools):
        self.graph, self.index, self.parser, self.judge, self.reranker = graph, index, parser, judge, reranker
        self.taxonomy, self.controller, self.mode = taxonomy, controller, mode
        self.checkpoint_dir = Path(checkpoint_dir) if checkpoint_dir else None
        self.tools_factory = tools_factory
        self.state_graph = make_state_graph()
        self.last_state = None
        logger = logging.getLogger("commerce.agent")
        if not logger.handlers:
            handler = logging.StreamHandler(sys.stdout)
            handler.setFormatter(logging.Formatter("%(message)s"))
            logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False

    async def run(self, request, prepare_only=False, prepared_seed=None, prepared_gate=None):
        if isinstance(request, dict): request = Request(**request)
        run_id = uuid4().hex
        path = self.checkpoint_dir / f"{run_id}.json" if self.checkpoint_dir else None
        log_path = str(self.checkpoint_dir.parent / "logs" / f"{run_id}.jsonl") if self.checkpoint_dir else None
        state = DiscoveryState(request=request, run_id=run_id, log_path=log_path, prepare_only=prepare_only)
        self.last_state = state
        tools = self.tools_factory(state, self.graph, self.index, self.taxonomy)
        deps = Dependencies(self, tools, path)
        try:
            tools.owner(request.user_id)
            if prepared_seed is not None:
                state.intent = await self.parser.parse(request.query, [])
                state.seed = prepared_seed.model_copy(deep=True)
                state.category_id = state.seed.provenance.get('category_id')
                state.context = UserContext(user_id=request.user_id, default_region="IN")
                try: tools.get_user_context(request.user_id)
                except Exception as e: state.warn(f"History unavailable ({type(e).__name__})")
                state.gate_a = prepared_gate
                state.seed_hash = hashlib.sha256(state.seed.model_dump_json().encode()).hexdigest()
                if prepared_gate and not prepared_gate.passed:
                    for issue in prepared_gate.issues: state.warn("Gate A unresolved: " + issue)
                result = await Retrieve().run(GraphRunContext(state=state, deps=deps))
                if isinstance(result, End): return result.data
                return (await result.run(GraphRunContext(state=state, deps=deps))).data
            return await self.state_graph.run(state=state, deps=deps, inputs=ParseIntent())
        except Clarification as e:
            state.warn(str(e))
            return finish(GraphRunContext(state=state, deps=deps), "no_match", "Cannot form an eligible search: " + str(e)).data
        except Exception as e:
            state.record({"stage": "error", "type": type(e).__name__, "message": str(e)[:600]})
            return finish(GraphRunContext(state=state, deps=deps), "validation_failed", f"Execution error (not a relevance rejection): {type(e).__name__}: {str(e)[:300]}").data
