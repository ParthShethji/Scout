# Agent Negotiation Marketplace — approval draft

Status: initial backend implemented and locally verified with mocks (32 PostgreSQL tests and two release/refund demo runs). Frontend deferred by the user. Supabase project created and schema/seed verified; application cloud connection pending DATABASE_URL. Live model/semantic embedding/payment integrations remain unverified. No dates assumed.

## Repository setup

Completed: created and switched to local `network-and-discovery` with an empty root commit and no tracked files. Existing discovery work remains on `discover-retrieval`; untracked local documents and files are preserved. No `main` was created and nothing was pushed.

This plan supersedes the older build-plan.md for this prototype. Signing, mandates, revocation, Prava, live pilots, reputation learning and production hardening in that document are out of scope.

## Decisions and proposed implementation defaults

1. Approved: enable 10% relaxation of the soft search target, but never exceed the explicit hard `max_amount`. If no separate soft target exists, skip budget relaxation. Final shortlist and quote eligibility must pass the hard cap. Approved: asking prices above the cap may enter the RFQ pool when the private seller floor is eligible. Show such a listing as an affordable shortlist option only after receiving and unsealing a valid quote within the hard cap. Before then it is only an RFQ candidate, with no affordability claim.
2. Approved: exploration is restricted to active sellers. Reserve a slot for an eligible new active seller; probation and suspended sellers remain excluded. Return fewer results when no eligible exploration candidate exists.
3. Location relaxation affects local preference only. Never relax delivery coverage, explicit hard location requirements, rails, stock, active status or the hard spending cap.
4. Numeric budget and reservation values are captured in private structured fields and removed from model inputs. The parser produces category, attributes and city; code attaches the budget. If budget is included in free text and cannot be safely separated, request structured input before calling the model. Neither buyer nor seller private price bounds go into prompts. Public offers and boolean acceptability responses may be seen by the model; numeric bounds and remaining headroom may not.
5. Track RFQ, negotiation and payment lifecycles separately. Preserve the requested deal states and add explicit unsuccessful negotiation outcomes; settlement tracks NONE, HELD, RELEASED and REFUNDED. TIMEOUT before payment closes the negotiation; TIMEOUT after hold refunds. DISPUTED prevents automatic release/refund until human resolution.
6. Idempotency is per deal and operation: `(deal_id, hold|release|refund)`. Repeating an operation returns its prior result; conflicting amounts or terminal operations are rejected. A single key shared across all three operations must not suppress valid later operations.

## Architecture

- Python API with FastAPI and Pydantic, one application with separated domain modules; Supabase-hosted Postgres with pgvector and ltree. Use the session pooler from the backend; no local database fallback. Marketplace tables live in a private schema outside the public Data API.
- Minimal React/TypeScript dashboard. One backend owns policy checks, state transitions and settlement.
- Interfaces: NeedParser, EmbeddingProvider, Ranker, Negotiator and Settlement. Provide deterministic mock implementations for external services, including crypto settlement. WeightedRanker is the default; CLM-8B remains a future replacement.
- Model use is limited to structured need parsing and bounded negotiation. SQL filtering, vector comparison, scoring, quote comparison, deadlines, limits and settlement orchestration run in code. Embeddings are a replaceable retrieval component, not an agent decision maker.
- Use integer minor currency units, explicit currencies, UTC timestamps and an injectable clock. Prototype seed/demo defaults to INR; the crypto mock must use explicit units and must not silently compare currencies.
- Public DTOs are allowlists. Private seller floors, buyer limits and taste profiles never enter seller-facing results or model prompts. Audit events record decisions and transitions without copying private bounds into public views.
- Limit checks run at every agent action boundary and again atomically before agreement and payment. `is_acceptable(offer)` returns a boolean; acceptance is independently revalidated in code.

## Task sequence and acceptance gates

### P0 — shared contracts and runnable foundation (A+B)

- Agree API shapes, private/public data boundaries, Limits, quote/offer schemas, interface contracts, enums and transition tables.
- Scaffold backend, dashboard, migrations, environment example and Supabase database setup after approval.
- Define spend-cap human approval before hold, quote validity, delivery timeout and bounded negotiation defaults as configuration.
- Set deterministic demo defaults: shortlist K=8, RFQ up to 30 qualified sellers, minimum 3 valid quotes, top 3 negotiation threads, maximum 6 turns per thread, bounded message size and fixed deadlines. Insufficient quotes produce an explicit incomplete RFQ, not an early winner.
- Gate: services boot, database extensions load, contracts validate and private/public boundary tests pass.

### P1 — schema, seed and labeled scenarios (B)

- Deliver schema.sql plus migrations: categories, agents, buyer_agents, listings, needs/limits, RFQs, quotes, negotiation threads/messages, deals, settlement operations and append-only events.
- Three-level categories, owner identity, seeded reputation, private seller floors, stock, shipping coverage and rails.
- Deterministic generator: approximately 60 sellers, 300 listings, 20 named edge cases and at least 8 labeled buyer scenarios.
- Approved seed domains: electronics (phones, tablets, laptops and accessories) and FMCG (packaged food, household supplies and personal care). Use three-level paths such as electronics.phones.smartphones and fmcg.household.cleaning. Default geography: Mumbai, Bengaluru and Delhi; prices in INR. P2P only.
- Approved evaluation approach: define expected eligible listing IDs, exclusion reasons, relevance grades and expected ranking tiers before tuning the ranker. Allow ties within equivalent tiers; keep hard eligibility separate from soft relevance. Include scenarios for phones, tablets, laptops, accessories, FMCG, delivery constraints, budget relaxation and sparse results.
- Main demo seed starts with buyers, sellers and listings. RFQ, negotiation and settlement edge cases are separate test fixtures.
- Edge cases cover the supplied list plus expired limits/quotes, no eligible rail, too few quotes, duplicate operations and competing acceptances.
- Gate: clean database loads reproducibly; counts, constraints, references and expected labels validate.

### P2 — discovery and evaluation (B; A supplies parser adapter)

- Structured need parser, code-owned budget merge and validation; deterministic parser for offline tests.
- SQL hard filters first, explicitly recorded safe relaxation stages, then exact cosine similarity within eligible candidates.
- Weighted feature scores: semantic, price percentile with cheap-outlier penalty, smoothed reputation, preference match and responsiveness. Normalize and expose per-feature contributions without revealing private price bounds.
- Owner diversity limit of two listings; eligible new-seller slot; generate shortlists only through this pipeline. Maintain a separate eligible RFQ pool up to 30.
- Treat descriptions as untrusted data; build ranking text from controlled catalog fields so injected instructions and keyword stuffing cannot improve rank in the paired fixtures.
- Gate: publish precision@5 per scenario and aggregate against checked-in labels; proposed aggregate target >=0.80, with a documented denominator for sparse eligible sets. Zero inactive, mismatched-rail, out-of-stock, undeliverable or hard-cap-ineligible results. Injected paired listing gains no rank.

### P3 — sealed RFQ and negotiation (A)

- Collect validated quotes behind a sealed read boundary. Quote contents are unavailable to buyer comparison, models and dashboard before the deadline. Enforce minimum quote count and expiry; shuffle using a recorded seed after unsealing.
- Compare valid quotes in code with fixed scoring and seeded tie-breaking independent of response time. Negotiate with the top 3, configurable up to 5.
- Isolated thread histories; bounded turns/messages; counterparty content is data. Private bounds are enforced by tools and acceptance code.
- Atomic winner selection with stock validation/reservation; close losing threads without leaking their contents. Reject late responses and double acceptance.
- Gate: adversarial prompts cannot cause above-limit acceptance; prompt-capture tests contain no private bounds; no cross-thread leakage; no early unseal. Across 1,000 seeded trials with five otherwise identical on-time sellers, each wins 15–25% of the time regardless of response order. Late quotes are ineligible by design.

### P4 — settlement and lifecycle integration (B)

- Persisted MockLedger implements hold, release, refund and status, including retry behavior, conflicts and restart recovery.
- Agreement -> hold -> delivery -> buyer confirmation -> release; delivery timeout -> refund. Dispute holds funds for human resolution. Human approval is required above the configured spend cap before hold.
- Validate races between confirmation, timeout and dispute transactionally. Refunds restore reserved stock where applicable.
- Optional Razorpay test-mode Route spike, timeboxed to under half a day. Verify actual test-account access and current documented capture/transfer/hold/release/refund behavior before committing to an adapter. If unavailable or incompatible, keep MockLedger and record the result. Never use live credentials or funds.
- Gate: hold/release, hold/refund, disputed hold, repeated and conflicting calls, concurrent terminal actions and persisted retries all pass. No release and refund for the same held funds.

### P5 — dashboard and repeatable demo (A+B)

- Short questionnaire for taste profile; need form with explicit private limits.
- Shortlist cards with feature breakdown and relaxation explanations; sealed RFQ countdown then compared quotes; isolated negotiation transcripts; deal/payment status and confirmation/refund actions.
- Show boolean guardrail outcomes without exposing private bounds in transcripts. Keep private owner inputs separate from seller-facing views.
- Deliver reset/seed/demo commands, setup README and evaluation report. Live-model demo is optional when credentials exist; deterministic mocks support the entire demo offline.
- Gate: run two independent seeded end-to-end deals successfully, demonstrate release and timeout refund, and inspect the UI for private-field leaks and sealed quote exposure.

## Work coordination

A owns parsing integration, RFQ, negotiation, guardrails and their dashboard views. B owns database/seed, discovery/ranking, settlement and dashboard foundation. Both agree P0 contracts first. P1 enables discovery integration; P2 supplies real eligible candidates to P3; P3 agreement contracts feed P4; P5 integrates all gates. Independent implementation may overlap after contracts are approved, but milestone completion requires the integrated gate to pass. These are workstream assignments, not authorization to spawn agents or create additional chats.

## Cut order and approval boundary

Cut optional Razorpay, then weak-vs-strong comparison, then exploration/diversity tuning, then dashboard polish. Preserve hard filters, sealed RFQ, reservation-price checks and Settlement interface.

Repository setup is complete. The user approved active-only exploration, 10% search relaxation, RFQ eligibility for above-asking-budget listings with eligible floors, electronics/FMCG domains and labels defined before rank tuning. Remaining implementation defaults are listed above. The user subsequently approved implementation and selected Supabase Free as the primary database. Cloud connection and validation remain pending account access.
