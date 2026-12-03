# User graph and marketplace integration

Branch: `codex/semantic-discovery-clm`, based on `codex/integrate-user-graph-network`. This branch merges both independent
histories. The standalone Kaggle project remains under `agentic_commerce/`;
the integrated backend is the root Python project.

## Global basket

The authenticated basket API and default frontend are documented in
[global-basket.md](global-basket.md). Its synthetic demo runs without a database
or models. The legacy routes below remain a separate application; startup no
longer initializes or seeds the database.

## Run

Use Python 3.12 and a separate virtual environment. From the repository root:

```sh
python3.12 -m venv .venv-integration
.venv-integration/bin/python -m pip install -r requirements.lock
.venv-integration/bin/python -m pip install --no-deps -e .
cp .env.example .env
# Fill DATABASE_URL using the existing Supabase session-pooler connection.
.venv-integration/bin/python -m marketplace seed
.venv-integration/bin/uvicorn marketplace.api:app --host 127.0.0.1 --port 8000
```

The existing single-operator API is still unauthenticated and intended for
loopback use. Payments remain simulated. The existing marketplace routes stay
available; integrated needs enter through the route below.

## API journey

1. Create a buyer with `POST /api/buyers`, or use the existing `buyer-demo` seed.
2. `POST /api/integrated/needs`, for example:

```json
{
  "buyer_id": "buyer-demo",
  "text": "Samsung phone with battery life",
  "city": "Mumbai",
  "features": ["water resistant"],
  "limits": {
    "max_amount": 4000000,
    "allowed_rails": ["razorpay"],
    "expires_at": "REPLACE_WITH_A_FUTURE_UTC_TIMESTAMP"
  }
}
```

3. `GET /api/needs/{need_id}/discovery`. The response includes `discovery_id`,
   a shortlist, RFQ candidates, warnings, and the graph execution trace.
4. `POST /api/needs/{need_id}/rfqs` with
   `{"discovery_id":"RETURNED_ID","deadline_seconds":15,"min_quotes":3}`.
   This consumes that saved selection and rechecks current eligibility. It
   never silently adds different listings. Omitting the ID selects the latest
   saved discovery for that need; supplying the ID is recommended.
5. Use the existing mock-quotes, unseal, threads, negotiate, accept, hold, and
   confirm routes described in [the backend guide](network-backend.md).

Missing features lower confidence and remain visible. Fixed product constraints
are never relaxed. No stock means `no_match`; graph execution errors remain
`validation_failed`. History service outages produce explicit warnings and
best-effort results under the same fixed constraints.

## Boundaries and scoring

- Supabase owns inventory, seller status, stock, prices, needs, RFQs, deals, and
  test settlement. The graph retrieves only a public snapshot of the eligible
  marketplace pool; the standalone 13,600-product CSV catalog is not used.
- Graph `product_id` equals marketplace `listing_id`; graph vendor ID equals
  owner ID. Buyer IDs are canonical. Historical fixture identities are never
  implicitly assigned to marketplace buyers.
- A shared registry maps all 1,062 graph leaves to marketplace paths, preserving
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
- The existing private-budget text guard applies before model calls. Put
  numerical specifications in structured fields; descriptions containing
  numbers are deliberately rejected by this prototype guard.
- Buyer caps and seller floors never enter graph model context, prompts, traces,
  or public results. Seller descriptions are excluded from graph ranking input.
- A listing whose asking price exceeds the cap may enter RFQ if backend policy
  permits negotiation. It is labeled `quote_required` and excluded from the
  affordable shortlist until a valid affordable quote is explicitly unsealed.
- `score` remains the marketplace score; `match.confidence` remains the graph's
  uncalibrated match score. `rank_score` is their equal-weight mean for ordering,
  not a probability. The displayed shortlist retains owner diversity and the
  eligible-new-seller slot among graph-scored candidates. Semantic search sees the eligible public pool before truncation. Up to 30
  final RFQ candidates are saved; model tool choices can return a smaller set.
- All model calls occur outside database transactions during graph discovery.
  Stock, rails, category, exclusions, and other hard constraints are rechecked
  when creating an RFQ, validating quotes, and accepting the deal.

## History and delivery

Default smoke mode uses actual completed purchase events in Supabase as history.
It does not pretend the buyer has the original fictional user's preferences.
`FixtureMemory` explicitly binds fixture users in tests/demos.

For Neo4j, set `USER_GRAPH_NEO4J_URI`, `USER_GRAPH_NEO4J_USER`, and
`USER_GRAPH_NEO4J_PASSWORD`. New purchase nodes use the `CommerceUser`,
`CommerceProduct`, and `CommercePurchase` labels so repeated purchases are
separate events. An optional server-owned `USER_GRAPH_BINDINGS` JSON file maps
buyer IDs to legacy user-graph IDs to reuse owner-scoped purchases and review preferences.
Never accept this identity binding from a shopper request.

Acceptance records a snapshot of purchased features. Confirmed test settlement
appends `graph.purchase_ready` in the same transaction. Unpaid, refunded, and
disputed deals do not create successful-purchase evidence. Events are stored
in the existing private append-only `events` table; no schema migration or new
browser access is needed.

```sh
.venv-integration/bin/python -m marketplace.sync_history
```

The worker initializes Neo4j uniqueness constraints and processes up to 100
pending events per invocation. Graph writes merge by deal ID; acknowledgment
is recorded only after success. A graph failure or crash before acknowledgment
can safely retry. Run the command again for the next batch; scheduling is not
installed automatically. Event-backed history is immediate; Neo4j history is
eventually consistent with worker delivery.

## Modes and verification

`USER_GRAPH_MODE=smoke` uses the upstream scripted controller, lexical embeddings,
and test classifier. It demonstrates orchestration, not live model quality.
For live graph reasoning install `.[live]`, provide Qwen3 1.7B through Ollama and
a CLM service via CLM_BASE_URL (default http://127.0.0.1:8700), and set
USER_GRAPH_MODE=live. CLM_MODEL defaults to clm-latest, with CLM_TIMEOUT=180
and optional CLM_API_KEY. The backend does not provision or download model weights.
Marketplace negotiation still uses its independently configured adapter.

```sh
.venv-integration/bin/python -m pytest -q
```

This runs the original graph suite, original marketplace suite, and integration
suite. Database tests create and remove unique `marketplace_test_*` schemas;
they do not reset the application schema. Neo4j tests remain opt-in. Live model
quality, external graph deployment, production authentication, and real payments
are not certified by smoke tests. Peer-user similarity and historical-product
inspection tools currently return no results in the integrated adapter.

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
