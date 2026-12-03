# Agentic commerce v4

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
Pydantic AI gives Qwen3 1.7B typed tools and their observations. The model selects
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

CLM-v0.1-8B replaces Tev in Gates A/B. Qwen3 1.7B performs generation and repairs.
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
Owned CLM processes stop before shopper phases, and Ollama unloads Qwen3 1.7B before
classifier phases. Model reloads increase latency. Live downloads only occur in
explicit notebook setup/service calls, never smoke mode or imports.
External CLM services can be used without the Kaggle phase manager.

Timestamped JSONL traces record tools, observations, Gate A field scores, repair
attempts, final seed locks, classifier errors, and per-offer components. They are
action/evidence logs, not private chain-of-thought. Exported archives omit weights
and service runtimes. The notebook payload and CHECKSUMS.json are reproducible.

Sources: https://github.com/Contrastive-LM/CLM and
https://huggingface.co/Contrastive-LM/CLM-v0.1-8B.
