# Instamart integration validation — 2026-10-21

## Implementation

- Official MCP endpoint: `https://mcp.swiggy.com/im`.
- Shared owner-scoped OAuth now supports independent Zepto and Instamart records, cookies, one-use state, refresh leases, callbacks and disconnects. Existing Zepto routes and callback aliases remain compatible.
- Instamart allowlists only `get_addresses` and `search_products`; MCP tool descriptions do not drive execution. Changed tool input schemas disable execution.
- Explicit saved-address selection is checked against the authenticated account, and its ID is sent with each search. Address versions invalidate earlier selections and prevent handoff under a changed context.
- Variant spin/SKU identity, exact rupee-to-paise conversion, pack descriptions/multipacks, stock/order limits and sponsored-product labels are normalized into the shared basket contracts.
- The provider is included in automatic quick-commerce discovery, has its own source filter, delivery picker and platform group. P2P remains independent.

## Executed checks

- 50 focused offline tests passed across Instamart, Zepto/OAuth, official Zepto and basket contracts.
- One isolated PostgreSQL test passed for provider-scoped state lookup, including cross-provider rejection and parameterized lookup. The temporary schema was removed; the application schema was not modified.
- TypeScript and Vite production build passed.
- Relay OAuth client registration with its localhost callback and configured scope was accepted.
- User completed Swiggy OAuth through the verification client. Authenticated initialization and tool listing succeeded.
- Live Relay API searches at the user's explicitly selected PG address in Bengaluru returned 10 eligible milk offers (2 packs of 500 ml requested) and 21 bread offers. Both lines matched and could be selected into an Instamart group.
- Instamart handoff revalidation succeeded with no checkout link, reflecting the current details-only handoff.

## Limits

No external cart, checkout, payment, order, address creation/deletion, or purchase-history tool was called. The demo reused the verified Swiggy session; a new human OTP journey through the application's own popup was not repeated. That callback flow and concurrent Zepto/Instamart login isolation are exercised with HTTP test doubles. Provider token revocation is not advertised and is not claimed on local disconnect.

The city is parsed from the currently observed formatted-address suffix and shown before selection; unfamiliar formats fail closed. Catalog search covers the first result page. Provider quantity caps are not reported as inventory counts. Fees, minimum orders, exact delivery deadlines, cart synchronization and real ordering remain outside this integration. Private cached credentials and full address responses are not committed.
