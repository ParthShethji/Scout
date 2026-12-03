# Current semantic-discovery branch

`codex/semantic-discovery-clm` updates both integrated and Kaggle discovery.
Current behavior supersedes older v3 notes below: taxonomy is semantic guidance;
inferred seeds may search across real inventory categories; explicit categories
and filters remain fixed. Filters replace constraint field names with legacy
input aliases. Region is IN and currency INR metadata. CLM-v0.1-8B replaces Tev;
Gate A permits two field-targeted repairs below 0.6, then best-effort results.
Gate B remains advisory. The dataset adds 1,000 leaves and 10,000 offers.
Read agentic_commerce/ARCHITECTURE.md and docs/integration.md for v4 contracts.
No local model downloads. Database-backed integration runs are deferred.
Use the additive marketplace.expanded_seed loader only when explicitly requested.

The following integrated/original import notes are historical context; preserve
their privacy, transaction, owner identity, and isolated-test database boundaries.

# Project context for future agents

## Integrated branch (current)

`codex/integrate-user-graph-network` merges `network-and-discovery` and
`user-graph`, preserving both histories. Run the integrated backend from the
repository root with Python 3.12, `requirements.lock`, and an editable install.
Read `docs/integration.md` for the API and deployment boundaries.

- `marketplace/user_graph.py`: shared request contract, taxonomy/attribute/money
  adapters, public marketplace catalog, and the original ReAct runtime.
- `marketplace/user_memory.py`: owner-scoped purchase/review context, explicit
  fixture/legacy identity mappings, and retryable Neo4j purchase projection.
- `marketplace/service.py`: integrated need/discovery entry points, saved
  selection consumed by RFQs, repeated policy checks, and settlement events.
- `marketplace/sync_history.py`: explicit worker for pending Neo4j deliveries.
- `checks/test_integration.py`: integration contracts and end-to-end cases.

Supabase remains authoritative for inventory and deals. Do not search the
standalone CSV product catalog when serving integrated requests. Graph product
IDs equal marketplace listing IDs. No implicit mapping to fictional users.
The graph only receives public inventory and non-financial constraints; private
spending caps and seller floors remain in backend checks. Keep marketplace
ranking, graph match confidence, and combined ordering scores distinguishable.

Integrated requests enter through POST /api/integrated/needs, followed by the
existing discovery and RFQ routes. Fixed categories cannot broaden. Persist
discovery selections in existing append-only events and recheck their IDs at
RFQ creation. Confirmed purchase events are transactional; graph delivery is
retryable and idempotent by deal ID. Refunds/disputes are not purchase evidence.

Default smoke history comes from real completed test-purchase events. Live
Neo4j history and Ollama models are optional and require separate verification.
The API is still a local single-operator prototype; payments are mocked.

Run `.venv-integration/bin/python -m pytest -q` from the root. Database tests
use unique temporary Supabase schemas and must not reset the application schema.
Keep credentials in ignored .env files. Do not copy unrelated untracked files
from the original checkout. The isolated integration checkout intentionally
does not contain that checkout's credentials.

Latest integration validation (2026-10-11): 100 tests passed, 2 live-Neo4j tests
skipped. See `reports/integration-validation.md` for tested scope and limitations.

## Original graph source

`user-graph` is an orphan branch with its own history. The project was imported
from `Agentic_Commerce_Kaggle_Project.zip` on 2026-10-11. Its 77 original files
are preserved under `agentic_commerce/`, including the notebook, fixtures,
historical reports, and checksum manifest.

Work from `agentic_commerce/` when running standalone notebook commands. Other untracked
files at the repository root may belong to previous work; do not add, delete,
or treat them as part of this import without a relevant user request.

## Standalone graph architecture

This is a product-discovery prototype, not a completed purchasing system.
The current v3 engine uses Pydantic AI and a typed Pydantic execution graph:
ParseIntent -> Investigate -> ValidateSeed -> Retrieve -> ValidateResults.
The shopper model selects tools; Neo4j holds the knowledge graph. Smoke mode
uses a CSV graph and deterministic test doubles. Live mode uses Ollama models
(Qwen3 4B and Tev1 0.8B), Neo4j, embeddings, and reranking.

The synthetic dataset includes 40 shoppers, 1,200 vendor-agent identities,
3,600 offers, and 72 category nodes. Stock exists only for smartphones,
headphones, laptops, and cameras. Vendor agents are registry records;
negotiation and purchases are future work.

## Code map

- `commerce/factory.py`: assembles live/smoke and react/legacy engines.
- `commerce/react_agent.py`: current execution graph.
- `commerce/react_controller.py`: model tools and controller.
- `commerce/graph_tools.py`: tool operations and retrieval constraints.
- `commerce/react_state.py`: state, traces, and logging.
- `commerce/confidence.py`: advisory result scoring.
- `commerce/graph.py`: CSV and Neo4j graph backends.
- `commerce/search.py`: structured, semantic, and BM25 retrieval.
- `commerce/models.py`, `llm.py`, `taxonomy.py`: schemas, model adapters, taxonomy.
- `commerce/pipeline.py`: older strict pipeline, selected with engine="pipeline".
- `build_notebook.py`: builds the notebook with embedded source/data.
- `tests/`: regression, ReAct, confidence, and optional Neo4j tests.

Read `README.md` and `ARCHITECTURE.md` inside the project for detailed behavior.
`LEGACY_PIPELINE.md` describes the old engine, not current v3 semantics.

## Behavioral constraints

Requested feature attributes are ranking targets, including required_attributes.
Missing attributes must be exposed and reduce confidence. Budget, region,
currency, brand/model, condition, color, exclusions, stock, and selected taxonomy
remain fixed constraints. No eligible inventory produces no_match.
Gate A and Gate B are advisory; low relevance does not trigger retry loops.
The current ReAct engine does not emit needs_clarification. Confidence is an
uncalibrated heuristic, not a probability. Classifier failure must be reported,
never replaced with fabricated evidence or scores.

## Local verification

Use a dedicated Python 3.12 environment. From `agentic_commerce/`:

```bash
python -m pip install -r requirements-smoke.txt
python -m pytest -q
python run_demo.py --mode smoke
python evaluate.py --mode smoke
```

Live requirements are in `requirements.txt`. Preserve Kaggle's torch/CUDA stack.
Consult `tests/test_neo4j.py` before enabling TEST_NEO4J integration tests.
Source changes may require rebuilding the embedded notebook and updating
CHECKSUMS.json. Keep generated caches and runtime logs out of commits.

The standalone VERIFICATION.md reports 54 passing tests and two skipped live
Neo4j tests. Those are upstream results. Import validation here checked exact
archive bytes, all supplied checksums, Python syntax, and notebook JSON;
it did not rerun the application suite or live models. Do not present bundled
historical outputs as newly executed tests or a verified Kaggle live run.
