# Agentic commerce discovery — Kaggle prototype

A runnable discovery pipeline from shopping request to validated vendor-agent shortlist.
**Negotiation, contacting vendors, checkout and purchasing are intentionally outside scope.**
All users, histories, vendors, policies, prices and offers in this project are synthetic. Model
names in fixture products are examples, not claims about real inventory, specifications or prices.

## Start on Kaggle

1. Import **Agentic_Commerce_Kaggle.ipynb** as a Kaggle notebook. It contains the source and
   all graph CSVs inside a checksummed embedded archive. No separate dataset upload is required.
2. Enable **Internet** in notebook settings. Select an available GPU accelerator for Ollama.
   GPU availability and quotas depend on your Kaggle account. CPU execution is possible but slower.
3. Leave `MODE = "live"`. Run cells in order. Setup installs pinned Python packages, starts local
   Neo4j Community and Ollama, downloads models, then checks the Tev endpoint.
4. Edit `QUERY`, `REQUEST_CONSTRAINTS`, and `TOP_K` in the request cell. Run that cell and the
   result cells again. The outputs show intent, seed, provenance, user history, agent routes,
   all gate dimensions and retry traces.
5. For a quick deterministic wiring check, choose `MODE = "smoke"` before running setup.
   Smoke mode uses CSV adjacency, a lexical test encoder, a fixture parser and a stub judge.
   **Smoke results do not demonstrate LLM or Tev accuracy.** There is no silent fallback from live.

The companion ZIP contains editable modules, the same notebook, precreated CSV/JSON datasets,
regression tests, evaluation scripts and saved verification outputs. Model weights are downloaded
at runtime; they are not bundled. The notebook extracts into `/kaggle/working/agentic_commerce`.
Internet is required for first-time package, database, runtime and model downloads. To work with
Internet disabled later, separately attach cached dependencies and model weights; this package
does not claim to be an offline model distribution.

## Decisions and sequence

```mermaid
flowchart TD
    U[Shopping request] --> P[Pydantic AI intent parser]
    P --> H[Category-scoped behavior graph]
    H --> S[Canonical seed and provenance]
    S --> A{Gate A}
    A -->|repair once| P
    A -->|validated| I[Product and attribute indexes]
    A -->|unresolved| C[Clarification]
    I --> G[Neo4j agent traversal]
    G --> R[Cross-encoder reranking]
    R --> B{Gate B}
    B -->|pass| V[Validated agent shortlist]
    B -->|retry budget remains| I
    B -->|exhausted| N[No validated result]
```

| Component | Choice | Reason |
|---|---|---|
| Intent parser and repair | Ollama `qwen3:4b`, `/no_think`, Pydantic AI `NativeOutput` | Small general-purpose structured-output model; local inference |
| Gates A and B | Ollama `tev1:0.8b` through `/v1/systemone` | Small dedicated decision model; optional `tev1:4b` for experiments |
| Schema validation | Pydantic 2 | Reject unknown fields, nonfinite/negative prices, invalid ranges and incompatible exclusions |
| Graph database | Neo4j Community 5.26.32 + Java 17/21 | Actual local Cypher traversal without a hosted database bill |
| Embeddings | `sentence-transformers/all-MiniLM-L6-v2` | 384-dimensional normalized vectors; separate product, attribute and category indexes |
| Semantic index | NumPy exact cosine | A few thousand offers need no external vector service; deterministic exact recall |
| Lexical search | BM25 + reciprocal-rank fusion | Preserves model names and complements semantic similarity |
| Structured indexes | Category/field/attribute inverted sets + numeric filtering | Apply mandatory constraints before vector ranking |
| Result reranker | `cross-encoder/ms-marco-MiniLM-L6-v2` | Independent query–result scoring beyond the bi-encoder |

These are practical free prototype choices, not a claim that one model is universally best or fastest.
Open-source software/local models remove per-request API charges; Kaggle compute remains quota-bound.
Embeddings and the cross-encoder use CPU by default to leave GPU memory for Ollama. Tev 0.8B is about
0.8 GB of downloadable weights; Tev 4B is about 4.5 GB. Pull sizes and runtime memory differ. Allow
several GB of free disk for runtimes, models and caches. The runtime logs the actual Ollama version
and pulled model digests; the Ollama installer artifact itself tracks the current release and is
checked for version >=0.35, rather than falsely described as a fully locked binary environment.

## Why Tev does not rewrite JSON

Tev selects among decision options and returns probabilities. It is not used as a free-form editor.
Gate A asks compact `noul` questions for category, subcategory, required/preferred attributes, every
constraint field (including null and empty values), and overall searchability. Deterministic code
validates vector shape/finiteness and creates provenance. Failed semantic fields are sent back to
the Qwen parser once. The regenerated intent passes the full canonicalization and gate sequence
again. A second failure asks for clarification. Tev confidence is not a calibrated chance of being right.

The adapter uses the documented `/v1/systemone` request shape, not `/api/chat`, and validates
every returned `noul` value. It rejects missing keys, string/boolean scores, NaNs and invalid ranges.
Requests are kept compact because the model's effective decision context is much smaller than a
headline context-window size. Model/API failures raise a visible error; they never grant approval.

## Constraint and history rules

- Explicit category/model/condition/color/brand/features stay mandatory. A canonical alias can
  change representation, not meaning. Unknown categories and unsupported attributes ask for clarification.
- Category resolution: exact canonical/history match, catalog alias, then conservative semantic
  match (cosine >=0.85 with >=0.08 margin). No invented category. Smoke mode disables semantic fallback.
- Request-level hard constraints are intersected with explicit query constraints. Two price maxima
  take the stricter value. Conflicting colors, brands, models or regions require clarification.
- History supplies **soft** preferences and an informational typical price. It does not invent a
  budget, forbid brands or change an explicit product model. An explicit request may contradict history.
- Reviews are restricted to the selected category and weighted using sentiment, confidence, rating
  and query-to-product cosine similarity. Similar past purchases are returned with their review ratings.
  Purchases and views add weaker evidence. The graph also returns semantically similar past searches.
  Search similarity is displayed as context; past search text alone is not promoted into a preference.
- Profile region is an auditable default when none is given. INR is the catalog currency default.
  There is no currency conversion; unsupported currencies/regions ask for clarification.
- Storage size, shipping deadline, warranty minimum and complex OR requirements are currently
  unsupported. The parser must flag these in `unresolved`; it must not drop them to obtain results.
  Because this is an LLM parser, checking such coverage on adversarial natural language remains
  part of live evaluation, not a formal guarantee.

## Graph data

`data/manifest.json` records exact counts. There is one JSON shopper and one UserAgent, 1,200
MarketplaceAgents, 1,200 Vendors, 3,600 Product offers, four categories, ten attributes, 12 reviews,
three past search events, three regions and two reusable policies.

The CSVs contain all requested node/relationship types and properties. Product IDs identify vendor
offers, so price and stock are unambiguous. Shared Product/Vendor/Attribute IDs connect behavior
and marketplace subgraphs in **one** Neo4j Community database. `SUPPLIED_BY` keeps the direction
you specified: `(Vendor)-[:SUPPLIED_BY]->(MarketplaceAgent)`.

Two small additions make the stated workflow possible:

- `(UserAgent)-[:ACTS_FOR]->(User)` gives the shopper agent an explicit identity.
- `(User)-[:SEARCHED]->(SearchEvent)-[:SEARCH_CATEGORY]->(Category)` stores past searches.

Dates are stored as ISO strings for parity with the CSV-only test backend. In this synthetic dataset,
there is at most one event per relationship type and endpoint pair. Production repeated purchases
or views should use distinct event nodes or event IDs; the idempotent demo importer is not an
append-only production event store.

CSV headers use Neo4j admin conventions (`id:ID(Product)`, `price:float`, `embedding:float[]`,
`start:START_ID(User)`, `end:END_ID(Product)`, `:TYPE`, `:LABEL`). Arrays use `;`.
Vector cells start empty because no fabricated embeddings are shipped. The live notebook computes
embeddings, persists them in Neo4j, and writes a separate `data_with_embeddings/` export.

The default importer reads these CSVs and sends typed, parameterized `UNWIND` batches over Bolt.
This works with notebook-local paths and avoids public CSV URLs/APOC. It is idempotent and does
not clear the database. Use its dedicated local database; example IDs are not tenant-scoped.
`neo4j/schema.cypher` includes native vector/full-text index examples for later expansion.
The active prototype search path is the in-process exact indexes, not those optional native indexes.

## Agent discovery

The product and attribute indexes identify eligible offers. Cypher then traverses:

`Product <- SELLS - MarketplaceAgent -> OPERATES_IN -> Region`

and joins vendor ownership and policies. Region eligibility is checked before shortlist truncation,
preventing wrong-region hits from hiding valid offers. Each result carries the actual agent ID,
vendor ID, region, reputation and policy text. Thousands of agents are graph records and lightweight
identities, not thousands of permanently loaded LLMs. No vendor is contacted during discovery.

## Gate B and retries

| Dimension | Implemented measurement | Decision role |
|---|---|---|
| `category_ok` | Exact canonical category and optional subcategory equality | Mandatory |
| `attributes_ok` | Required attributes are a subset of result attributes | Mandatory |
| `constraints_ok` | Recheck model, brand, condition, color, price, currency, stock, exclusions and region | Mandatory |
| `semantic_fit` | Cross-encoder sigmoid score against original user text | Mandatory prototype threshold 0.12 |
| `user_context_fit` | Signed normalized overlap with category-scoped historical preferences | Ranking tie-break and diagnostic; unknown without history |
| `centroid_similarity` | Cosine of original-query embedding and centroid of returned valid products | Returned-set threshold 0.15 |
| `centroid_drift` | `1 - centroid_similarity` | Diagnostic; larger means more drift |
| `discrimination` | First-minus-last cross-encoder score in returned ordering | Advisory; undefined for one result |
| `tev_relevance` | Tev decision score for intent fulfillment for each eligible shortlisted result | Mandatory prototype threshold 0.60 |

Sigmoid scores, Tev scores and thresholds are **not calibrated commerce probabilities**. The
cross-encoder was trained for document relevance, so use `evaluate.py` and additional labeled
commerce pairs before interpreting them as quality estimates. Low separation alone does not fail
a set of equally good alternatives. History is a soft signal, not a veto over explicit intent.
Gate B validates a bounded shortlist, returns up to top-k passing offers, and checks the centroid
of that returned set. Rejected candidate checks remain in the trace.

Search attempts are bounded to three: original-query hybrid retrieval (30), canonical-query
lexical-weighted retrieval (70), then a wider canonical pool (120). Cross-encoder scoring covers
each retrieved pool; Tev checks a bounded shortlist of `top_k * (attempt+2)`. The validated seed is
hashed and checked for immutability. No retry raises the price or changes the model. If the exhaustive
structured/region filter has no candidates, return `no_match` immediately. Gate failures after the
budget produce `validation_failed` with an empty result list. `ready` may contain fewer than top-k.

## Editing and running locally

Python 3.11+ is recommended. Install `requirements.txt` in an environment with a working PyTorch
installation. On Kaggle, keep its preinstalled CUDA/PyTorch stack. For CPU-only local testing, install
the official CPU PyTorch wheel first.

```bash
python -m pip install -r requirements-smoke.txt
python -m pytest -q
python run_demo.py --mode smoke
python evaluate.py --mode smoke
```

Live mode requires local Neo4j and Ollama services; the notebook starts them. In Python/Jupyter:

```python
from commerce.runtime import start_neo4j, start_ollama
from commerce.factory import build
from commerce.models import Request, Constraints
start_neo4j("runtime")
start_ollama("runtime")
agent = build(".", mode="live")
result = await agent.run(Request(
    query="I want a refurbished iPhone 17",
    constraints=Constraints(max_price=60000, region="IN"),
))
```

Use notebook `await`; do not call `asyncio.run()` inside an already running notebook event loop.
Every run can be exported as JSON. `outputs/` holds sample smoke and validation artifacts.
Run `TEST_NEO4J=1 python -m pytest tests/test_neo4j.py -q` only after starting the dedicated database.

## Troubleshooting

- **No GPU:** select an available accelerator; CPU is supported but may be slow. Increase parser
  request timeout in `commerce/llm.py` only if logs show continued healthy inference.
- **Ollama <0.35 or `/v1/systemone` unavailable:** upgrade Ollama. Do not substitute chat completion
  and treat prose as a classification result.
- **Downloads fail:** enable Kaggle Internet; check the printed hostname, notebook logs and quota.
  No fallback silently converts live mode to a stub. Model weights may need a new session to retry.
- **Torch/torchvision/transformers import failure:** restart the kernel after installation and inspect
  versions. This text-only project does not need torchvision; use a compatible Kaggle image rather
  than upgrading its entire GPU stack indiscriminately.
- **Neo4j fails:** inspect `runtime/neo4j-console.log` and the distribution's `logs/neo4j.log`.
  The setup uses the official Community Java entry point because service launchers can assume
  process discovery unavailable inside notebook containers. Java 17 or 21 is required.
- **Memory pressure:** keep sentence-transformers on CPU, use Tev 0.8B, reduce the catalog using
  `python -m commerce.data --agents 200`, and start a clean database/index cache for that new dataset.
- **Gate rejection of plausible results:** inspect field and result scores first. These are experimental
  models/thresholds; gather labeled errors before changing thresholds. Do not remove hard constraints.

The local Neo4j instance disables authentication and binds to loopback only. This setup is for
synthetic notebook data, not a publicly exposed deployment. Stop the services with the last cell.

## Sources checked

- [Tev1 models, decision endpoint and limits](https://ollama.com/library/tev1)
- [Qwen3 4B](https://ollama.com/library/qwen3:4b)
- [Pydantic AI Ollama and native output](https://pydantic.dev/docs/ai/models/ollama/)
- [Ollama Linux installation](https://docs.ollama.com/linux)
- [Neo4j installation](https://neo4j.com/docs/operations-manual/current/installation/linux/tarball/)
- [Neo4j Java requirements](https://neo4j.com/docs/operations-manual/current/installation/requirements/)
- [Neo4j CSV import](https://neo4j.com/docs/operations-manual/current/import/)
- [MiniLM embedding model](https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2)
- [Cross-encoder scoring](https://www.sbert.net/docs/cross_encoder/usage/usage.html)
- [Kaggle notebooks](https://www.kaggle.com/docs/notebooks)

See `VERIFICATION.md` for the exact tested scope and remaining integration limits.
