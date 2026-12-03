# Unified Zepto and P2P validation — 2026-10-16

## Implemented

The default basket provider registry now uses the official reviewed Zepto adapter alongside the existing authoritative P2P provider. The UI keeps the basket open during OAuth and provides saved-address selection. Each catalog search verifies the three allowlisted tool schemas, binds the selected address in the same MCP session, then normalizes product variants, integer paise, stock and unambiguous pack sizes. Duplicate variants are removed.

Address context is owner-bound and versioned. Changing it makes earlier selections stale, blocks selecting their snapshots and prevents refreshing a handoff against a different delivery context. Original offer evidence is retained. Private budgets never enter catalog tool arguments. No cart, payment, purchase-history or order tools are exposed.

## Executed verification

- 43 focused tests passed: basket, OAuth/generic MCP and official Zepto integration contracts. These include mixed-provider discovery, address requirements, cross-owner denial, location mismatch, schema drift, unserviceable address, changed-address selection/handoff rejection and unknown fees.
- Frontend TypeScript and Vite production build passed.
- Python compilation and `git diff --check` passed.
- Live authenticated API check: 2 packs of 500 ml milk returned 4 eligible Zepto offers; bread returned 8; a synthetic refurbished phone returned 1 authoritative P2P listing. All three lines matched and selected into two provider groups.
- Zepto group handoff refreshed live price/availability successfully and returned the explicit no-direct-link limitation. No cart or order tool was called.
- Browser showed the shared basket, both provider groups and the P2P buying panel opened from the selected phone.

The live check reused the user's already authorized Zepto login in a private local verification harness. The harness uses an unpredictable local access credential and a unique temporary database schema, with synthetic P2P inventory and mocked seller quotes. It does not seed or reset the application schema. Existing complete P2P simulated settlement results are recorded separately in `p2p-buying-validation.md`; they are not claimed as newly rerun here.

## Remaining boundaries

Zepto checkout/cart synchronization is not implemented. Handoffs preserve selected details; fees, minimum-order requirements, ETA and checkout status remain unconfirmed. The new in-app OAuth popup/callback path is covered locally but a fresh human OTP login through this exact application path was not repeated; live searches reused the prior authorized session. Production identity provisioning and real P2P payments remain outside this prototype. No model downloads or production deployment were performed.
