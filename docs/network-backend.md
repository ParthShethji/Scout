# Agent Negotiation Marketplace

Backend foundation originally built on `network-and-discovery`. A need becomes a scored shortlist, a sealed RFQ, isolated negotiation threads, and a deal with held test funds. See [integration](integration.md) for the user-graph entry point. The frontend is deferred; its existing draft is not part of the backend acceptance gate.

## Run the backend

The integrated branch requires Python 3.12. Run these commands from the repository root.

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.lock
.venv/bin/python -m pip install --no-deps -e .
.venv/bin/python -m marketplace seed
.venv/bin/uvicorn marketplace.api:app --host 127.0.0.1 --port 8000
```

Interactive backend API documentation: <http://127.0.0.1:8000/docs>. The API is a local, single-operator prototype without authentication. Run it on loopback; it is not a public multi-user API.

The startup seeds only an empty catalog. Existing seed data and transactions are preserved. No JWTs, signing, crypto escrow or live payments are implemented.

## Supabase

Cloud project: [agent-negotiation-marketplace](https://supabase.com/dashboard/project/byrrqhxvmvjezvrkhdnl), Mumbai (`ap-south-1`), Free plan confirmed at creation. The schema and 60-seller / 300-listing catalog have been applied and verified through the Supabase plugin.

The application uses a direct PostgreSQL connection through Supabase's **Session pooler** (port 5432), not the public REST API. Put the connection URI into the ignored `.env` file:

```dotenv
DATABASE_URL=postgresql://postgres.PROJECT_REF:URL_ENCODED_PASSWORD@SESSION_POOLER_HOST:5432/postgres?sslmode=require
```

Use the exact URI from **Supabase → Connect → Session pooler**. The plugin does not supply the database password. `DATABASE_URL` is required for the API, demo, evaluation and database tests. Missing or non-PostgreSQL configuration fails immediately; there is no local database fallback.

```sh
.venv/bin/python -m marketplace check-db
```

See [Supabase setup](supabase-setup.md). PostgreSQL uses `marketplace` as a private schema and `extensions` for pgvector/ltree. All 13 tables have RLS enabled and no browser policies; `anon` and `authenticated` cannot use the schema. The trusted backend currently uses the project's database owner connection. The informational “RLS enabled, no policy” advisories are intentional deny-by-default behavior, not an invitation to add public policies.

Supabase is the database for development, demos and tests. No local database or Docker setup is provided.

## Backend flow

1. `POST /api/buyers`: questionnaire answers become soft preferences and normalized ranking weights.
2. `POST /api/needs`: free-text need plus private `limits`, city, optional category and hard attributes. Amounts are integer INR paise; timestamps must carry a timezone. Hard `max_amount` and softer `search_target` are distinct.
3. `GET /api/needs/{id}/discovery`: SQL hard filters, safe relaxation, exact vector comparison, weighted scores, two listings per owner, and an eligible new-active-seller exploration slot. Suspended/probation, stock, shipping, rails and hard cap are never relaxed. Asking prices above the cap can enter RFQ if their private floor qualifies, but cannot appear as affordable before a valid unsealed quote.
4. `POST /api/needs/{id}/rfqs`: invite up to 30 eligible listings. `POST /api/rfqs/{id}/mock-quotes` simulates sellers; `/quotes` accepts structured seller quotes. Contents stay hidden until explicit `/unseal` after the deadline. Insufficient valid affordable quotes produces `INCOMPLETE`.
5. `GET /api/rfqs/{id}/threads`: top three quotes enter isolated threads. `/api/threads/{id}/negotiate` makes one counteroffer; `/is-acceptable` exposes only a boolean. Six turns and six reservation checks maximum. Acceptance rechecks limits independently; `/accept` atomically reserves stock and closes losing threads.
6. `/api/deals/{id}/hold`, `/confirm`, `/dispute`, `/resolve`: idempotent test ledger operations. Human approval is required above the configured approval threshold, independently of the hard spending cap. Confirm releases held funds; timeout refunds; disputes remain held for human resolution.

The API sweeps deadlines every 10 seconds while running. On restart it sweeps again, so persisted expired deals are recovered. There is no cloud scheduler yet: Supabase storing the data does not run the Python worker. `POST /api/deadlines/sweep` also runs the sweep explicitly.

### Example need

```json
{
  "buyer_id": "buyer-demo",
  "text": "A Samsung phone in good condition",
  "city": "Mumbai",
  "search_target": 2800000,
  "limits": {
    "max_amount": 3000000,
    "allowed_rails": ["razorpay"],
    "expires_at": "REPLACE_WITH_A_FUTURE_UTC_TIMESTAMP",
    "approval_threshold": 5000000
  }
}
```

For parsed free-text requests, keep budget amounts in structured fields. The prototype rejects numeric/budget-bearing descriptions before any model call; explicit structured category input bypasses model parsing. Descriptions in listings are never passed into an LLM or used for ranking.

## Agents and embeddings

Defaults: deterministic parser, negotiator, token-vector embedding provider and `MockLedger`, so evaluation runs without API keys. The embedding mock is **not** a pretrained semantic model; reported relevance scores measure the controlled seed catalog, not real-world semantic retrieval quality. `NeedParser`, `EmbeddingProvider`, `Ranker`, `Negotiator` and `Settlement` are replaceable interfaces; CLM-8B is not integrated.

Optional real local model adapters are included for Ollama structured output:

```dotenv
OLLAMA_MODEL=your-installed-model
OLLAMA_BASE_URL=http://127.0.0.1:11434
```

Model traffic contains sanitized product input or the current thread's public offers/history only. No buyer spending cap, seller floor, other thread or full database record is provided. Code validates proposals before sending or accepting them. Provider HTTP contracts are tested with a mock transport; a live model must be configured to verify its behavior. No model is downloaded automatically.

Both `razorpay` and `crypto` rails currently use `MockLedger` in INR paise. Crypto is a simulated rail with no token conversion or blockchain. Razorpay Route was not enabled because no test account credentials/access were supplied; no live payments are possible.

## Verification and repeatable demo

```sh
.venv/bin/pytest -q
.venv/bin/python -m marketplace evaluate --output reports/evaluation.json
.venv/bin/python -m marketplace demo --output reports/demo.json
```

The demo uses an injected clock to exercise sealed quotes, negotiation, hold/release and hold/refund without waiting days. Repeated ledger calls are included. It runs against the configured Supabase database, creating test deals and reserving/restoring seed stock. Tests and evaluation instead create unique `marketplace_test_*` schemas in that database, seed them, and remove only those schemas afterward. The main `marketplace` schema is never reset by tests. A database account with permission to create schemas is required. Database tests require network access.

- `fixtures/scenarios.json`: eight buyer scenarios.
- `fixtures/labels.json`: expected eligibility, exclusion reasons and graded relevance tiers derived from independent catalog rules, not ranker output.
- `scripts/freeze_labels.py`: regenerate labels only when the seed/specification changes; do not regenerate them to hide ranking failures.
- `reports/evaluation.json`: precision@5, coverage, NDCG within the candidate pool, negative violations and 1,000 fairness trials. Sparse/empty scenarios are explicitly reported; empty precision is null, not a success.
- `reports/demo.json`: verified release/refund outcomes.
- `docs/backend-status.md`: completed checks and remaining integration limits.

`schema.sql` is the local bootstrap snapshot; `migrations/001_initial.sql` mirrors the initial schema. The Supabase migration history contains the applied `marketplace_foundation` migration. `scripts/export_seed.py` exports SQL client-side for plugin seeding, with no server file reads.

## Deliberate prototype tradeoffs

Database mutations use one transaction lock to make double acceptance and conflicting settlement operations deterministic at this small scale. This is not designed for high throughput. A model call currently holds that transaction; use row-level coordination before scaling. Private price bounds are absent from model context, but bounded acceptability queries can still reveal an approximate boundary. The audit log is append-only via database triggers, without signatures or hash chaining.
