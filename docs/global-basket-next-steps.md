# Global basket: remaining implementation plan

Reviewed 2026-10-14 against `codex/semantic-discovery-clm`, commit `0448c15`.
Source: the supplied 26-page PDF, “Global commerce basket, tiered discovery, and independent platform journeys”.
This is a code-grounded implementation proposal, not an implementation or a live validation report.

## Outcome and release boundary

One authenticated owner maintains one persistent basket. Each line independently searches permitted sources in quick-commerce, ecommerce, then P2P order. Qualified results stop that line; provisional results remain visible while searching continues. Selection is explicit. Platform groups can become ready and hand off independently.

Release 1 includes official Zepto discovery, authoritative marketplace P2P discovery, structured entry, natural-language interpretation, transparent coverage and confidence, and revalidated handoffs. Ecommerce is explicitly unconfigured. Real ordering, payment, automatic basket-triggered negotiation, and atomic cross-platform checkout remain outside this release. Existing P2P transactions remain available through an explicitly authorized handoff.

## What the branch already provides

| Area | Evidence in current code | Remaining change |
| --- | --- | --- |
| Authoritative P2P inventory | `marketplace/discovery.py`, `user_graph.py`, `category_registry.py` | Extract a budget-optional deterministic provider path; preserve actual IDs/categories and fixed filters. |
| Semantic/category-free discovery | `GraphDiscovery`, `commerce/search.py`, `checks/test_semantic_contract.py` | Reuse retrieval capabilities without ReAct orchestration or mandatory gates. |
| Owner history | `marketplace/user_memory.py` | Bind to authenticated identity and tolerate unavailable history; existing owner binding alone is not API authentication. |
| Saved selections and RFQ checks | `Marketplace.graph_discovery`, `start_rfq`, `_eligible`, `_rfq_eligible` | Map explicit basket allocations into an exact saved-selection handoff; do not hand off the whole shortlist. |
| Negotiation and test settlement | `marketplace/service.py`, `settlement.py` | Preserve transaction invariants and existing events; keep automatic execution outside basket discovery. |
| Persistence | `schema.sql`, `marketplace/db.py` | Add basket/operation/provider storage, revision control, leases and incremental migrations. |
| Frontend | `frontend/src/main.tsx` | Replace single-search state with a persistent basket and independent platform groups. |
| Kaggle packaging | `agentic_commerce/build_notebook.py`, `commerce/runtime.py` | Embed the same new coordinator, fake providers, optional validators and configurable model runtime. |

## Important changes to existing behavior

1. `NeedInput.limits` is mandatory, and `create_graph_need` checks it before discovery. New basket discovery needs its own request contract with optional private budgets; transaction limits belong at P2P execution entry.
2. `parser_input` rejects digits, currency markers and many number words. Replace this on the new path with financial-expression extraction and private references, while preserving model numbers, quantities and pack sizes.
3. `GraphDiscovery.prepare` always parses, rejects `intent_type != product_search`, and invokes seed preparation. `GraphDiscovery.run` invokes ReAct. Straightforward structured discovery must bypass all generative interpretation and tool selection.
4. `commerce/react_agent.py` executes Gate A and Gate B, including targeted repair. New discovery uses stage assessments and bounded optional ambiguity review instead. Preserve historical event readers and explicitly version the new path.
5. `marketplace/discovery.py` assumes budget/rail authorization, searches in relaxation stages and stops when it has at least five candidates. Basket routing stops on a qualified offer satisfying the requested quantity. It must not inherit parent-category broadening or silently relax explicit requirements.
6. The existing API has no authenticated principal dependency. A submitted `buyer_id` must not establish basket ownership or authorize provider credentials.
7. API startup currently calls `database.initialize(); seed(database)`. Separate explicit setup/fixture commands from normal startup before the new application path is exercised.
8. `Database.tx` acquires a schema-wide advisory lock. Do not change settlement serialization casually; introduce appropriate short, row-scoped basket/worker transactions so unrelated lines can progress independently.
9. Existing events use UUID identity and a timestamp, with no explicit replay sequence. New polling and streaming need a durable ordered sequence and schema versions.
10. The UI posts to `/api/needs`, creates a buyer per search, and holds one need/RFQ/deal in component state. It does not yet use the integrated semantic endpoint or a stable authenticated owner.
11. The shopper is currently `qwen3:1.7b`; prompts contain `/no_think`. Live setup provisions CLM and swaps GPU phases. Model changes require configuration and runtime work, not just replacing a model string.

## Recommended delivery sequence

### 0. Establish a safe baseline and identity boundary

- Prepare a dedicated Python 3.12 environment using the integrated dependency specification. The inspected `.venv` currently reports Python 3.9.6; do not use it as the supported release baseline.
- Separate model-free tests from database/live tests before running broad suites. Keep database tests deferred until explicitly scheduled, using unique scratch schemas only.
- Define an authenticated-principal interface and server-owned mapping to canonical owner IDs. Fake principals are permitted only in tests; real provider connections require verified sessions.
- Choose the application authentication mechanism before implementing the live connection milestone. Keep backend-owned tables private and enforce owner checks at every resource boundary.
- Add explicit migration/bootstrap commands and opt-in seed commands. Normal startup must not seed inventory.
- Record old discovery/selection/event schema versions and the compatibility policy. Keep old stored records readable; route new basket searches exclusively through the new coordinator.

Acceptance: deterministic test setup does not contact providers, load models, seed application inventory or require a purchase authorization; owner spoofing is rejected at the new API boundary.

### 1. Basket contracts, persistence and fake-provider demonstration

Suggested shared modules under `agentic_commerce/commerce/discovery/`: `contracts.py`, `providers.py`, `eligibility.py`, `assessments.py`. These modules must not import FastAPI, PostgreSQL connections or live credentials.

Suggested application modules: `marketplace/basket_service.py`, `basket_repository.py`, `basket_api.py`, and an authenticated-principal adapter.

- Define basket, line revision, source policy, discovery offer, per-requirement evidence, allocation, platform group, operation and handoff contracts. Keep `DiscoveryOffer` separate from the negotiation `Offer`.
- Store current basket state plus versioned append-only events. Add records for baskets, line revisions, allocations, groups, discovery operations/attempts, offer snapshots, handoffs and provider connections.
- Enforce one active basket per owner at database level. Scope idempotency keys to owner and command; reject key reuse with a different payload. Use expected-revision checks for edits and selections.
- Keep pack count, pack size, total amount and available quantity distinct. Default quantity splitting to disabled; explicit permission is required for multiple allocations for one line.
- Maintain separate discovery, selection and handoff states. Editing requirements invalidates affected results and readiness; archiving retains history and cancels unsent work.
- Group selected allocations by provider connection, location, currency, execution type and seller/transaction identity where applicable.
- Use integer paise and decimal quantity arithmetic. Store private budgets separately from public offers and ordinary discovery events.
- Supply fake quick-commerce and P2P adapters, and a memory repository for offline tests. Persistent SQL behavior needs its own later scratch-schema evidence.

Acceptance: add milk × 2, bread × 1 and a refurbished phone; retrying the command does not duplicate lines; explicit selection creates separate fake-platform groups; reload preserves the SQL-backed basket when integration validation is enabled. Discovery, selection and handoff are distinguishable.

### 2. Deterministic per-line discovery and durable workers

Suggested shared modules: `coordinator.py`, `source_policy.py`, `ranking.py`; application module: `marketplace/discovery_worker.py`.

- Normalize complete structured requests without generative calls. Preserve nonempty product text even when taxonomy has no match.
- Search eligible providers concurrently within a line's active tier. Advance lines independently; skip only known incompatibilities. Record ecommerce as unconfigured rather than pretending it was searched.
- Implement default order, allowed tiers, provider restrictions, explicit order, search-further and compare. Comparison preserves an existing selection until an explicit replacement.
- Evaluate fixed requirements as pass/fail/unknown, then classify offers as qualified/provisional/rejected. Unknown stock, fees or delivery evidence cannot become invented facts.
- Stop automatic discovery only on relevant qualified results with sufficient quantity. At exhaustion distinguish genuine no-match from unavailable coverage; preserve provisional and partial candidates.
- Record assessments after interpretation, retrieval, matching, eligibility and ranking, with evidence, scorer versions, latency and separately named scores.
- Return operation IDs promptly. Persist progress and expose polling plus an event stream from one ordered event sequence.
- Claim work with leases and attempt/fencing tokens. At commit, recheck owner, line revision and active attempt. Ignore duplicate or late responses after edits, cancellation or lease takeover.
- Keep provider/model work outside database transactions. Enforce provider concurrency limits and serialize account-level location mutations when necessary.
- Initial configurable budgets: 10-second provider reads, one transient transport retry within the attempt budget, 60-second operation deadline, one semantic reformulation per provider/line and two per line overall. Unchanged reformulations stop immediately.

Acceptance: a slow or failed grocery provider does not block the phone; satisfied lines never query later tiers; P2P-only remains P2P-only; restart/lease takeover cannot apply stale results; structured requests make zero generative calls.

### 3. Authenticated Zepto capability check and adapter

The official Zepto repository documents the hosted MCP, OAuth and localhost callback options: https://github.com/zeptonow/mcp/blob/main/README.md . This review checked documentation only, not an authenticated connection or its tool schemas.

- Establish browser OAuth bound to the owner/connection session, with state and PKCE handling. Verify actual accepted redirect URI/port and registration behavior rather than assuming all localhost variants work.
- Inspect the authenticated tool list and schemas. Review only the operations needed for connection, location resolution, search and revalidation; save fingerprints and sanitized fixtures.
- Confirm what the provider actually returns for variants, pack sizes, quantity, stock, fees, delivery evidence, expiry and handoff URLs. Unsupported capabilities remain explicit.
- Implement encrypted credential storage, refresh/revocation and disconnect. Isolate caches by owner, connection, location, query and filters. Keep credentials out of traces and notebook exports.
- Normalize results through the shared offer contract. Default expiry is 60 seconds, shortened by provider expiry. Location changes invalidate location-dependent results.
- Refresh/revalidate selected groups, recalculate known totals, recheck budgets and save immutable handoff snapshots. Return supported URLs or selected details plus a capability limitation; do not invent deep links.

Acceptance: an authenticated structured request returns real location-specific results and can prepare a supported handoff without changing the cart or placing an order. This milestone requires the user's interactive provider login. Missing handoff support is a reported limitation, not a claimed completion.

### 4. Authoritative P2P adapter and exact-selection handoff

Suggested application module: `marketplace/discovery_adapters/p2p.py`.

- Adapt existing inventory access, category registry, public catalog, semantic retrieval, ranker and owner history. Integrated searches must never use standalone CSV inventory.
- Separate discovery constraints from purchase limits/rails. Preserve backend-only financial checks where relevant; do not fabricate a large authorization merely to satisfy `NeedInput`.
- Apply semantic relevance before candidate truncation, preserve actual listing categories and owner diversity, and distinguish marketplace ranking from semantic/heuristic assessments.
- Treat above-budget quote-required listings as provisional for affordability, not as qualified purchases. Do not impose refurbished condition simply because the source is P2P.
- At explicit P2P entry, require valid transaction authorization and recheck selected listing IDs/categories, stock, filters and rails. Save an exact selection that the existing RFQ path can consume.
- Map line/group references to existing need and transaction identities. Handoff preparation itself must not start or drive negotiations.
- Preserve settlement, refund, dispute and purchase-history rules. Never copy the entire basket cap into each new P2P need.

Acceptance: a selected phone enters the existing authorized P2P flow using saved IDs; other lines remain intact; changed inventory is rejected; existing transaction regressions still pass.

Sequencing note: implement the P2P adapter immediately after milestone 2 if Zepto authentication/capability access delays milestone 3. Its code does not depend on Zepto being live.

### 5. Natural-language interpretation and optional validation

- Extract recognizable financial expressions before any model call and substitute opaque references. Preserve product numbers and measurements. Unresolved financial scope stays unresolved; it is not interpreted as no budget.
- Interpret all submitted lines in one schema-constrained call, with evidence spans, source instructions and unresolved portions. Structured values override inference; conflicting explicit inputs produce a conflict.
- On timeout or invalid output, preserve sanitized original text, valid structured fields and deterministic source restrictions; continue provisionally without inventing line boundaries or dropping requirements.
- Bound interpretation to 15 seconds and at most one additional generative ambiguity review per operation. Ambiguity review cannot solve missing authentication or unknown provider facts.
- Add `off`, `clm` and `small_model` validation backends, defaulting to off. Load no CLM runtime when disabled. Count logical rounds and underlying HTTP calls separately; bound batching to adapter payload limits.
- Validate all suggested reformulations against original requirements, source policy, retry counts and remaining deadline. Validator failures record unknown confidence and preserve ordinary discovery outcomes.
- Make shopper/model controls configurable. Benchmark the PDF's Gemma E4B/E2B candidates against the existing Qwen baseline after verifying runtime availability/capabilities. This review does not establish their latency or quality.

Acceptance: structured entry remains at zero interpretation calls; ordinary multi-line natural language uses one; private amounts never reach model/provider requests; validation-off makes zero classifier calls; failures still preserve usable requirements and honest uncertainty.

### 6. Basket frontend, Kaggle parity and release evidence

- Introduce a minimal basket UI after milestone 2, then complete it against real adapters here. Use stable authenticated identity; stop creating a buyer on every search.
- Display per-line progress, qualified/provisional candidates, coverage gaps, stale selections and independent group readiness. Add explicit select, edit/archive, search-further, compare and handoff controls.
- Display known totals and unknown fees separately. A handoff is not an order/payment; external activity remains unknown without authoritative evidence.
- Use the same coordinator/contracts in Kaggle with fake providers and standalone fixtures. Keep setup in the existing setup cell, local model downloads disabled, and optional CLM in its isolated environment.
- Remove Qwen-specific prompt assumptions from shared code, preserve model warmth where supported, and capture model/runtime/digest/quantization/settings. Measure memory before concurrent model residency on the two-T4 target.
- Rebuild embedded sources, fixtures, documentation and checksums; validate notebook JSON, embedded-file completeness and smoke execution.
- Test owner isolation, concurrent edits, stale/duplicate responses, provider schema changes, unknown fees/stock, pack mismatches, shared fees/minimums, provider instruction-like text, and all P2P compatibility boundaries.
- Use fake execution adapters only to test extension contracts for independent success/failure, deduplicated events, unknown order outcomes and shared-budget reservations. Do not emit future states as real release-1 outcomes.

Acceptance: report local model-free tests, isolated database tests, authenticated Zepto checks and Kaggle GPU/model benchmarks separately. Measure acknowledgment latency, first useful line result, provider/ranking/model latency, call counts and product-match/requirement-preservation quality.

## First implementation batch

Start with baseline/identity interfaces, shared contracts, basket persistence and mutation semantics, fake providers, then deterministic routing. Finish this batch with a reproducible milk/bread/phone demonstration and tests for duplicate adds, conflicting edits, stale responses, source restrictions and zero generative calls.

Do not start by replacing Qwen with Gemma or enlarging CLM. Neither supplies the missing basket, provider abstraction, authenticated ownership or independent discovery lifecycle.

## Review evidence and outstanding decisions

- Read all 26 PDF pages and inspected the routing diagram; inspected current source, schema, frontend, runtime and test definitions.
- No application tests, database operations, authenticated provider calls or model benchmarks were executed during this planning review. Historical test counts in repository reports are not a current-branch verification.
- Open implementation decisions: application authentication mechanism; actual Zepto OAuth registration/callback support and tool schemas; key-management mechanism for encrypted connections; measured model choice after Kaggle benchmarks.
- Existing code and unrelated untracked files remain unchanged. This roadmap is the only new repository file from the review.
