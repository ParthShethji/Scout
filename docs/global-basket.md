# Global basket implementation

The basket API and UI implement persistent, owner-scoped lines and independent
provider handoffs. They do not place external orders. The legacy transaction API
remains separate. The original design/acceptance checklist is in
[global-basket-next-steps.md](global-basket-next-steps.md).

## Reproducible offline demo

Use Python 3.12 with the repository dependencies installed. From the repository root:

```sh
.venv-integration/bin/uvicorn marketplace.basket_demo:create_app --factory --host 127.0.0.1 --port 8011
```

In another terminal:

```sh
cd frontend
BASKET_API_PROXY=http://127.0.0.1:8011 npm run dev -- --port 5174
```

Open http://127.0.0.1:5174 and enter `basket-demo`. Add milk (quantity 2), bread,
and refurbished iPhone. Search, select candidates, and prepare each handoff.
Every offer and credential in this demo is synthetic; storage is in memory and
resets on restart. It requires no database, model or provider account.

For a terminal demonstration of the shared coordinator:

```sh
.venv-integration/bin/python agentic_commerce/basket_demo.py
```

## Persistent backend

Install the existing locked dependencies and editable package in a dedicated
Python 3.12 environment. OAuth/MCP adds the optional dependencies:

```sh
.venv-integration/bin/python -m pip install -e '.[providers]'
.venv-integration/bin/uvicorn marketplace.basket_api:create_app --factory --host 127.0.0.1 --port 8000
```

Supply `DATABASE_URL` and `BASKET_TOKEN_OWNERS` in the process environment (or
use uvicorn's `--env-file .env`). The latter is a JSON object mapping SHA-256
bearer-token digests to canonical marketplace owner IDs. Generate strong tokens
outside the frontend, keep their digests in backend configuration, and distribute
tokens privately. No client-supplied owner ID is trusted. This local prototype
uses configured credentials, not a production login/SSO service; restart the
API after changing the mapping. Only the synthetic demo has a public credential.

The additive `basket_schema.sql` is included by explicit `Database.initialize()`.
An existing deployment must provision these tables deliberately before running
the basket worker. Neither API startup initializes nor seeds the database.
Do not reset the application schema or use the expanded inventory loader for
this feature. Database-backed verification now includes isolated-schema marketplace regressions and the basket-to-P2P transaction journey; see reports/p2p-buying-validation.md.

`PostgresBasketRepository` locks one owner's basket per mutation. Commands use
idempotency keys and expected revisions. Discovery returns an operation ID,
persists queued work, and uses expiring leases and line-revision fencing. A
restart can resume queued/expired work. Edits and cancellation discard late
results; they do not stop unrelated lines. Provider/model calls run outside
transactions. Events are append-only; private credentials and budgets are not
included in ordinary event payloads.

## API contract

All basket routes except the OAuth callback require `Authorization: Bearer …`.
Mutation requests require `Idempotency-Key` and a JSON `revision` from the latest
basket response. Reuse the same key/body to retry a command. Conflicting keys
or revisions return 409. `/docs` exposes the exact request schemas.

| Endpoint | Purpose |
| --- | --- |
| `GET /api/basket` | Lines, results, selections, groups, totals and revision |
| `POST /api/basket/lines` | Add structured `lines` |
| `POST /api/basket/requests` | Interpret natural-language `text` and optional location |
| `POST /api/basket/lines/{id}` | Replace request or archive a line |
| `POST /api/basket/budget` | Set private integer `budget_paise` or clear it |
| `POST /api/basket/discovery` | Queue `line_ids`, mode `search`, `further` or `compare` |
| `GET /api/basket/operations/{id}` | Poll durable discovery status |
| `POST /api/basket/operations/{id}/cancel` | Cancel outstanding line work |
| `POST /api/basket/lines/{id}/selection` | Explicit snapshot/quantity allocations |
| `POST /api/basket/groups/{id}/handoff` | Refresh and save an immutable handoff |
| `POST /api/basket/lines/{id}/p2p-need` | Explicitly authorize a selected P2P item with legacy `limits` |
| `GET /api/basket/events` | Ordered events |
| `GET /api/basket/events/stream` | Finite SSE stream; reconnect to reauthenticate |
| `GET /api/basket/providers` | Configured providers and connection states |

For example, `lines` can contain:

```json
{"text":"milk","quantity":2,"pack_size":"500","pack_unit":"ml","location":"Mumbai","budget_paise":10000,"sources":{"tiers":["quick_commerce","ecommerce","p2p"]}}
```

Each line searches tiers independently and stops at qualified results unless
comparison is requested. Missing stock, fees, serviceability or requirement
evidence stays unknown/provisional. No ecommerce adapter is currently configured.
A transient provider failure gets at most one retry; default reads are bounded
at 10 seconds and operations at 60 seconds. There is no automatic model-driven
query reformulation in this implementation.

Groups retain provider, connection, location, currency and seller boundaries;
P2P lines remain separate. Shared fees count once. Unknown totals are not shown
as zero. Explicit split quantities are checked collectively against line caps.
Selected offers expire and are refreshed before handoff. A handoff records
`execution=unknown`, not a purchase, delivery or payment.

## Zepto connection and capability boundary

Configure `BASKET_CONNECTION_KEY` with a persistent Fernet key and
`ZEPTO_REDIRECT_URI` with the provider-approved callback URL. Install the
`providers` extra. The UI connect action uses owner-bound state, PKCE and an
HttpOnly browser-session cookie. Tokens are encrypted in the backend aggregate.
Use HTTPS outside loopback. Preserve the encryption key across restarts.

Connection endpoints are under `/api/basket/providers/zepto`: POST `connect`,
POST `disconnect`, and GET `schema`. The callback supports `/callback` and
`/api/basket/providers/zepto/callback`. Query secrets are removed from uvicorn
access logs; configure equivalent redaction in any reverse proxy.

The default adapter now uses the reviewed official `list_saved_addresses`,
`select_saved_address`, and `search_products` contracts. Connect Zepto in the
basket, complete login in the new tab, then choose a saved delivery address.
Use `localhost` for both the frontend and OAuth callback so the browser's
session cookie reaches the callback. Login stays separate from the basket tab.

GET `addresses` returns the authenticated owner's saved addresses with no-store
caching. POST `address` accepts `address_id`, basket revision and idempotency key.
It saves the selected delivery context only for that owner. Each search creates
an MCP session, verifies the reviewed input/output schemas, selects that address
and searches in the same session. The line's city must match the selected
address's locality; a mismatch stays visible instead of silently changing it.
Changing address invalidates earlier Zepto selections and fences handoff refreshes.

Prices are integer paise, duplicate variants are removed, and unambiguous pack
sizes are normalized. Fees, minimum orders and delivery deadlines remain unknown
unless supplied as evidence. No cart, payment or order tools are callable through
this adapter. Zepto offers use the same selection/grouping UI as P2P; handoffs
recheck price and stock and save selected details. Direct checkout links are not
yet verified, so no deep link or cart synchronization is invented.

`ZEPTO_REVIEWED_CONTRACT` remains an optional override for the older generic
request-scoped adapter. Leave it unset to use the built-in official integration.
The reviewed schema file ships as package data; schema drift fails closed.

## P2P and model boundaries

P2P reads public inventory from PostgreSQL only. Seller floors never leave the
backend. Delivery fees remain unknown because the legacy inventory schema does
not supply them. The explicit `p2p-need` endpoint saves exact listing IDs for the
existing RFQ path and requires fresh transaction limits. It currently supports
one selected unit and rejects constraints the legacy flow cannot enforce.
Collective delegated limits cannot exceed the basket cap. These authorizations
are conservative and are not automatically released; they are not fund holds.
Preparing a handoff never starts RFQs or negotiation. The UI exposes Buy selected item for authoritative P2P selections and Continue buying for prepared journeys. Its private authorization form leads to sealed quotes, negotiation, explicit deal acceptance, test-fund hold, delivery confirmation and disputes. All buying routes verify the canonical owner and persist idempotent actions atomically. Seller quote delivery is external to this UI; the browser verification harness supplies simulated quotes, while the ordinary API does not invent quotes automatically.

The default matcher is lexical and labeled as a heuristic. `SemanticMatcher`
accepts an already-loaded encoder/reranker through application injection; it
never downloads models. Basket P2P discovery does not yet reuse owner history,
marketplace diversity ranking or quote-required affordability. Those remain
integration work; the legacy discovery route retains its existing behavior.

Structured entry uses zero generative calls. Optional
`BASKET_INTERPRETER_MODEL` enables one schema-constrained call to an already
installed Ollama model. Monetary expressions are extracted/redacted before the
call; unsupported or ambiguous interpretations remain unresolved. Optional
`BASKET_AMBIGUITY_MODEL` allows one advisory review. `BASKET_VALIDATOR` defaults
to `off`; `clm` and `small_model` use explicitly configured existing services.
Validation cannot change fixed constraints or routing. Logical rounds and
underlying HTTP calls are counted separately. No local models were downloaded.

## Notebook and remaining validation

The rebuilt notebook defaults to the same shared basket coordinator and fake
providers in smoke mode. `COMMERCE_ENGINE=legacy` retains the previous graph
workflow. Optional Kaggle setup is explicitly gated, checks two GPUs, and
records runtime/model metadata. It has not been run on Kaggle GPUs.

Offline verification covers routing, privacy, owner isolation, idempotency,
lease fencing, edits/cancellation, fee/cap calculations, handoff refresh,
interpretation failure, and mocked OAuth/MCP schema drift. The isolated-schema database and P2P validation results are documented in reports/p2p-buying-validation.md. Kaggle model quality/latency/memory benchmarks remain unverified. No production readiness or real purchase verification is claimed.

## Buying API and Zepto verification follow-up

`GET /api/basket/lines/{id}/buying` returns the selected item, private authorization, sealed/open RFQ, negotiation threads and simulated deal status. `POST` to the same path accepts `revision`, `action` and optional `thread_id`, with the usual bearer credential and idempotency key. Actions are `request_quotes`, `open_quotes`, `negotiate`, `accept`, `hold`, `confirm`, and `dispute`. A quote request invites only the saved listing and requires one eligible quote. Thread identifiers must belong to the owner's exact need. Dispute resolution remains a separate human-review workflow.

The loopback-only `python -m marketplace.verify_zepto` helper starts on port 8012 by default. Its private start URL is stored in ignored `.data/zepto-start-url`. `ZEPTO_VERIFY_PORT` and `ZEPTO_REDIRECT_URI` can be set for a provider-approved callback. Tokens stay encrypted in memory; successful inspection saves schemas in `.data/zepto-tools.json`. It never calls product search, cart or ordering tools. Callback registration is not yet verified: on 2026-10-14, the advertised `/register` endpoint returned HTTP 403 for both documented portless and port-8012 loopback callback variants. The API now reports `oauth_registration_forbidden`. Resolve provider registration access before asking a shopper to log in; a successful metadata fetch alone does not establish login support.

On 2026-10-15 the documented mcp-remote client successfully registered, completed user OAuth and listed 23 tools. Controlled comparisons identified localhost callbacks as accepted while the tested 127.0.0.1 variants returned 403. Use `http://localhost:8000/oauth/callback` for the application example. The official adapter now establishes session store context before each search. See the updated diagnosis in reports/p2p-buying-validation.md.

On 2026-10-16 the unified integration added in-basket address selection and official catalog normalization. See `reports/zepto-unified-validation.md` for current verification and limitations.

## Swiggy Instamart

The default registry now includes `instamart` beside `zepto` in quick commerce,
followed by the existing P2P provider. Set `BASKET_CONNECTION_KEY` and
`INSTAMART_REDIRECT_URI=http://localhost:8000/oauth/callback` to enable Connect.
Use `localhost` consistently for the frontend and callback. The shared callback
resolves the owner and provider by one-use OAuth state, with separate browser
cookies for Zepto and Instamart. Credentials, refresh leases and delivery choices
are isolated by owner and provider. Swiggy's published metadata does not advertise
revocation, so disconnect removes local credentials without claiming remote revocation.

Connect Instamart, finish Swiggy's login, choose a saved address, then search with
Automatic order or Instamart only. Automatic discovery queries both configured
quick-commerce providers; it does not stop after whichever one responds first.
Each request's location must match the provider's selected locality. Providers
with different saved cities are not silently compared as if they deliver to the
same destination. Changing source sets the new-item city to that provider's
selected city when available. Existing lines remain unchanged.

Only `get_addresses` and `search_products` are allowlisted. The adapter pins their
input schemas in `instamart_reviewed_tools.json`. It lists bounded address pages,
validates the chosen ID against the authenticated account, and passes that ID on
every search. The current address response contains a formatted address rather
than a city field; the adapter extracts the city from the trailing Indian address
format, displays it for explicit user selection, and rejects an unrecognized
format. It does not infer coordinates or send addresses to another provider.

Each spin/SKU variant becomes a distinct offer. Rupee prices convert exactly to
integer paise; pack labels remain visible, including multipacks. Stock/order
limits remain conservative, sponsored products are labeled, and fees/minimum
orders/checkout links remain unknown. Only the first catalog page is searched.
Recheck & prepare handoff refreshes the selected variants and saves details; it
does not transfer them into Swiggy's cart, check out, or place an order.

See `reports/instamart-validation.md` for executed verification and limitations.
