# P2P buying and Zepto verification — 2026-10-15

The authenticated basket UI now exposes spending authorization, quote request/opening,
negotiation, explicit deal acceptance, simulated fund hold, delivery confirmation,
and disputes. GET/POST buying routes enforce the canonical need owner. Mutations,
command deduplication, basket revision and append-only events commit in one database
transaction. Existing settlement and exact-listing eligibility checks are reused.
No real payment adapter is enabled. Seller responses remain simulated in testing.

## Executed validation

- Broader marketplace/database regression run: **93 passed in 565.98 seconds**.
  Command: `RUN_BASKET_DB_TESTS=1 .venv-integration/bin/python -m pytest -q checks --tb=short`.
  This run started before the final ownership test and registration-error test were added.
- Final focused database run: **3 passed in 30.93 seconds**. Covers duplicate
  concurrent mutations, persistence across repository instances, stale revision
  rejection, append-only events, exact selected-listing RFQ, sealed quotes,
  negotiation retry deduplication, deal/hold/release and cross-owner API denial.
  Command: `RUN_BASKET_DB_TESTS=1 .venv-integration/bin/python -m pytest -q checks/test_basket_database.py --tb=short`.
- Final basket and mocked OAuth/MCP suite: **36 passed**. Includes the new safe
  registration-forbidden error and absence of saved credentials after failure.
- These counts overlap and must not be added together.
- All database fixtures use newly created `marketplace_test_<uuid>` schemas.
  Application-schema inventory was not reset, seeded or migrated.

## Zepto result

Official protected-resource and authorization metadata returned HTTP 200 and
advertised `https://auth.zepto.co.in/register`. Actual registration POSTs returned
HTTP 403 with a generic Forbidden response, both for the documented
`http://127.0.0.1/callback` and `http://127.0.0.1:8012/callback`. This does not
establish the cause: provider access policy, request requirements or an upstream
filter may be involved. No authenticated tool schemas, account details, tokens,
product results, carts or orders were obtained. Login and live search remain blocked.

A loopback verification helper is available as `python -m marketplace.verify_zepto`.
It uses encrypted in-memory credentials and only lists tool schemas after login.
Port 80 binding was denied by the local OS; its default is unprivileged port 8012,
whose provider acceptance is unverified. No system privileges or browser security
protections were changed to bypass either failure.

## Browser and build verification

On 2026-10-15, the new buying panel was exercised against a temporary PostgreSQL
schema populated with synthetic seed inventory. Authorized ₹40,000 for the
selected Samsung Phone 1; requested and opened its sealed quote; ran one policy-
checked negotiation turn; explicitly accepted ₹30,000.01; held test funds; then
confirmed delivery and verified state RELEASED. The rejected counteroffer remained
blocked by the existing seller-floor policy. No real funds moved. The test server's
quote generator is separate from the production API. Screenshot:
`/tmp/p2p-buying-verified.png` (local artifact, not committed).

The final frontend TypeScript/Vite production build passed. Python compilation
and `git diff --check` passed. No notebook-embedded files changed in this batch.

## Updated Zepto diagnosis — 2026-10-15

The earlier registration blocker was narrowed by testing Zepto's documented
`mcp-remote` client (npm version 0.15.1) with an isolated ignored credential cache.
Registration succeeded, the user completed OAuth, and initialization connected to
`zepto-mcp-server` 1.0.0 using protocol 2025-06-18. Authenticated tools/list returned
23 tools. This supersedes the earlier suggestion of a general provider access block.

Controlled Python registration comparisons returned HTTP 403 for both
`http://127.0.0.1/callback` and `http://127.0.0.1:8012/callback`, but HTTP 201 for
`http://localhost:8012/oauth/callback`. Both minimal and extended-scope metadata
succeeded with the localhost callback. The observed discriminator is the callback
configuration, not Python versus Node. The full provider-side reason is unknown.
The environment example and verification helper now use localhost and the API
supports/redacts `/oauth/callback` as well as the existing callback aliases.
All 13 mocked OAuth/MCP tests pass after this change.

The actual search_products schema accepts query and pageNumber, not a request-
scoped location. The first live milk search returned Store not selected. Location
serviceability and store/address selection are separate session-context tools.
The existing basket adapter must therefore remain gated until session/location
binding is implemented and verified. Login success does not yet mean live basket
search is integrated. No cart/order/payment tools were invoked. Address and token
data are excluded from this report and committed fixtures.

## Live location and search verified — 2026-10-15

After the user explicitly authorized choosing any location for testing, selected
one existing Mumbai delivery address through `select_saved_address` in the
already authenticated mcp-remote session. Store selection succeeded. A subsequent
`search_multiple_products` call with queries milk and bread returned two sections
of 10 rows each with real product names, integer paise prices, pack sizes and stock
quantities. Both sections contained a duplicate variant, so basket normalization
must deduplicate by provider/store/variant identity. Example observed item prices:
Amul Taaza 500 ml ₹30 and English Oven Sandwich White Bread 400 g ₹42.
These are observations at verification time, not guaranteed checkout totals.

No cart, checkout, order, payment or purchase-history tools were invoked. Saved
address details, coordinates, store IDs and credentials are excluded from this
report. The live MCP login → location → product search journey is verified;
production basket session/location binding and adapter wiring remain separate work.
