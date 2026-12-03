from pathlib import Path

Path('agentic_commerce/ARCHITECTURE.md').write_text('''# Agentic commerce v4

## Execution and knowledge graphs

Neo4j stores Category, Product, Attribute, Vendor, MarketplaceAgent, User, Review,
purchase and policy relationships. CSVGraph implements the same smoke interface.
Seller agents are registry identities, not independent running LLM processes.
The deterministic dataset contains 40 shoppers, 1,400 seller agents and 13,600
offers. Thirty taxonomy parents contain 1,062 leaves; 1,000 additional leaves each
have ten offers. All data is synthetic. Existing product IDs/history are retained.

The separate Pydantic execution graph is:
ParseIntent -> Investigate -> ValidateSeed -> [RepairSeed -> ValidateSeed] ->
Retrieve -> ValidateResults. Two seed repairs maximum; one retrieval phase.
Pydantic AI gives Qwen3 4B typed tools and their observations. The model selects
tools within investigation/retrieval and submits typed phase decisions.

## Taxonomy and seeds

Taxonomy lookup supplies bounded embedding-ranked suggestions, plus exact aliases.
It is a reference, not a compulsory schema for the shopper's understanding.
The controller may reject suggestions and propose inferred search_text with no
canonical category. This searches actual inventory across categories; it never
creates categories at request time or invents products. A supplied request
category_id remains fixed. Each result retains its actual category.
Seed provenance distinguishes taxonomy, request, history and model inference.

Filters are optional: min_price, max_price, brand, model, product_family,
condition, color and excluded_brands. Only explicit user requirements populate
them. iPhone is a family; iPhone 17 is an exact model. Unspecified price/color/model
stay empty. Features (including required_attributes) rank results; missing ones
are returned and reduce confidence. History supplies evidence-backed soft preferences.
No matching explicit filters means no_match; filters are not relaxed.

Region IN and INR prices are service metadata, not filters. Legacy constraints,
raw_constraints and product_constraints inputs are normalized to filters,
raw_filters and product_filters. Legacy IN/INR values are accepted and removed;
unsupported values and conflicting aliases fail validation. New output uses
the new names. Constraints remains a Python import alias for Filters.

## Validation and repairs

CLM-v0.1-8B replaces Tev in Gates A/B. Qwen3 4B performs generation and repairs.
CLMJudge uses a configurable /v1/systemone endpoint with typed noul questions,
strict finite [0,1] scores, timeouts and explicit error reporting. Configuration:
CLM_BASE_URL (default http://127.0.0.1:8700), CLM_MODEL (clm-latest),
CLM_TIMEOUT (180 seconds), and optional CLM_API_KEY.

Gate A evaluates semantic seed fields and overall searchability at threshold 0.6.
A low score invokes a bounded Qwen patch. Code accepts only flagged fields,
preserves structured filters and explicit query requirements, and recomputes
embeddings/provenance. Category patches are atomic parent/leaf changes; category
changes discard stale category history. Attribute refinements enrich search
meaning without erasing original requested features. Money and exclusions are
never automatically changed. Unchanged/repeated seeds stop repair early.

After two repair attempts (three assessments), remaining uncertainty is reported
and eligible results are returned at low confidence. Classifier outages create
unknown scores, not fabricated evidence or relevance-driven retries. The final
seed hash is locked before retrieval. Gate B is advisory and never retries.

## Search and scoring

Semantic retrieval is the default for product-first, agent-routed and fallback
search. Code first enforces explicit filters, stock and IN routes, then ranks by
embedding similarity. Agent discovery ranks by best eligible product similarity.
Hybrid BM25 remains an explicit optional tool; it is not the default fallback.
Cross-encoder semantic relevance is the primary final sort signal, with confidence
and history as tie breakers. A lexical smoke encoder is always labeled as a test double.

Confidence remains an uncalibrated heuristic: 40% requested attribute coverage,
30% cross-encoder semantic fit, 20% classifier relevance and 10% history fit.
Unknown history contributes neutrally; an unavailable classifier contributes
zero while its reported component stays null. Missing features, unresolved seed
warnings, seed confidence below 0.6, classifier relevance below 0.6/unavailable,
or semantic fit below 0.12 cap confidence at 0.49. Set similarity below 0.15 also
caps confidence. These thresholds require live evaluation and calibration.
ready and low_confidence both carry results. validation_failed denotes execution
failure; no_match denotes no eligible inventory. No user clarification loop runs.

## Kaggle runtime and logs

The notebook preserves Kaggle's torch/torchvision/torchaudio versions for the
application. An isolated CLM environment installs its own vLLM dependencies.
The pooling Qwen3-8B backbone uses float16 across two T4 GPUs; CLM heads run on CPU.
Owned CLM processes stop before shopper phases, and Ollama unloads Qwen3 4B before
classifier phases. Model reloads increase latency. Live downloads only occur in
explicit notebook setup/service calls, never smoke mode or imports.
External CLM services can be used without the Kaggle phase manager.

Timestamped JSONL traces record tools, observations, Gate A field scores, repair
attempts, final seed locks, classifier errors, and per-offer components. They are
action/evidence logs, not private chain-of-thought. Exported archives omit weights
and service runtimes. The notebook payload and CHECKSUMS.json are reproducible.

Sources: https://github.com/Contrastive-LM/CLM and
https://huggingface.co/Contrastive-LM/CLM-v0.1-8B.
''')

Path('agentic_commerce/README.md').write_text('''# Agentic commerce v4: semantic discovery lab

Open `Agentic_Commerce_Kaggle.ipynb` in a fresh Kaggle session with Internet and
two T4 GPUs. Run cells in order. The notebook includes all source and synthetic
CSV fixtures; no separate dataset attachment is needed. Live setup downloads
Qwen3 4B, the CLM Qwen3-8B backbone/head, and embedding/reranking models on Kaggle.
Live model quality and two-T4 startup are not certified by local smoke tests.

The agent uses taxonomy as semantic guidance, can infer search meaning when no
category fits, and automatically repairs low-confidence Gate A fields twice at
most. CLM-8B judges; Qwen3 4B generates. No user clarification is required.

```python
from commerce.factory import build
from commerce.models import Request, Filters
agent = build('.', mode='smoke')
result = await agent.run(Request(query='iPhone refurbished', filters=Filters(), top_k=10))
```

No price, color or exact model is assumed in this example. Explicit filters are
enforced. Feature targets remain soft and missing features are reported. Region
is always IN; prices use INR. Legacy constraint names remain accepted on input.

## Local model-free verification

Use Python 3.12. From this directory:

```sh
python -m pip install -r requirements-smoke.txt
python -m pytest -q
python run_demo.py --mode smoke
python evaluate.py --mode smoke
```

Smoke uses a scripted controller, regex parser, lexical embeddings and fake
classifier. It tests software behavior, not live semantic/model accuracy.
Neo4j tests remain opt-in via TEST_NEO4J. Do not use an application graph for tests.

## Data and notebook regeneration

The default taxonomy has 1,062 leaves under 30 parents. Existing 3,600 offers are
preserved; 1,000 additional leaves have ten offers each, giving 13,600 offers and
1,400 seller-agent identities. All data, prices and reviews are fictional.
The new product types are curated in commerce/catalog_expansion.py.

```sh
python -m commerce.data_v2 --root data
python -m pip install nbformat==5.10.4
python build_notebook.py
```

The builder embeds current source/data, clears notebook outputs, and updates
CHECKSUMS.json. Existing historical outputs remain historical. Custom taxonomy
files can be passed with --taxonomy; graph import uses stable IDs and MERGE.
Regenerating with fewer categories does not delete old Neo4j nodes: use a fresh
dedicated demonstration graph for a replacement dataset.

## Integration

The repository-root marketplace shares this discovery implementation but uses
authoritative Supabase listings. It never substitutes this CSV catalog. An
explicit additive fixture loader is available as `python -m marketplace.expanded_seed`
from the repository root; it is not run automatically. See ../docs/integration.md.

ARCHITECTURE.md documents behavior and scoring. VERIFICATION.md distinguishes
historical results from current validation. LEGACY_PIPELINE.md describes only
the opt-in old strict engine, not the v4 ReAct runtime.
''')

p = Path('docs/integration.md')
s = p.read_text()
s = s.replace('Branch: `codex/integrate-user-graph-network`.', 'Branch: `codex/semantic-discovery-clm`, based on `codex/integrate-user-graph-network`.')
s = s.replace('the standalone 3,600-product CSV catalog', 'the standalone 13,600-product CSV catalog')
start = s.index('- Explicit mappings cover')
end = s.index('- The existing private-budget', start)
s = s[:start] + '''- A shared registry maps all 1,062 graph leaves to marketplace paths, preserving
  existing paths. Additional legacy grocery mappings remain supported.
- Taxonomy is semantic guidance. An inferred seed can have no canonical category;
  discovery then searches existing marketplace categories. Explicit category_path
  remains fixed. Each listing retains its actual category.
- Marketplace amounts and limits remain integer INR paise. Optional product_filters
  min_price/max_price use INR rupees; fractional paise are rejected. These filters
  apply in backend checks; caps and seller floors never enter graph context.
- Use features for soft feature targets; hard_attributes retains explicit backend
  requirements. product_filters supports brand/model/product_family/condition/color/
  exclusions and optional prices. Only stated filters apply. iPhone means a family,
  not an exact model. Region IN and currency INR are service metadata.
- Legacy product_constraints input remains accepted. New output uses filters names;
  conflicting aliases and unsupported legacy region/currency values are rejected.
''' + s[end:]
s = s.replace('Up to 30 candidates\n  enter graph reasoning. Model tool choices can return a smaller set.', 'Semantic search sees the eligible public pool before truncation. Up to 30\n  final RFQ candidates are saved; model tool choices can return a smaller set.')
s = s.replace('For live graph reasoning install `.[live]`, provide local Qwen3 4B and Tev1 0.8B\nthrough Ollama at its default loopback endpoint, and set `USER_GRAPH_MODE=live`.', 'For live graph reasoning install `.[live]`, provide Qwen3 4B through Ollama and\na CLM service via CLM_BASE_URL (default http://127.0.0.1:8700), and set\nUSER_GRAPH_MODE=live. CLM_MODEL defaults to clm-latest, with CLM_TIMEOUT=180\nand optional CLM_API_KEY. The backend does not provision or download model weights.')
s += '''
## Version 2 selections and expanded fixtures

Seed preparation includes Gate A and up to two targeted repairs before the need's
search scope is finalized. Classifier failure is explicit; low confidence can
continue to best-effort results. Gate B does not retry. Models run outside DB
transactions. Preparation traces are retained with discovery output.

Version 2 discovery events record search scope and actual result categories.
RFQs consume saved listing IDs, recheck filters/category changes, and record
their selected categories in an append-only rfq.selection event. Later quote and
acceptance checks enforce that snapshot. Purchased history uses the listing's
actual category, including category-free searches. Existing needs/events remain
readable; no destructive schema migration is required.

After normal database setup, explicitly run `python -m marketplace.expanded_seed`
to add all category paths, 10,000 synthetic new-category listings, and six iPhone
family examples. The loader uses ON CONFLICT DO NOTHING and preserves existing
rows. It is never called by startup or discovery. This change did not execute it
against any database. Database-backed validation is deferred by user request.
'''
p.write_text(s)

p = Path('AGENTS.md')
s = p.read_text()
s = '''# Current semantic-discovery branch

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

''' + s
p.write_text(s)
