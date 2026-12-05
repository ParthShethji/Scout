# Progress

One entry per day: what works, testnet addresses / HashScan links, and what's next.

## Day 1 — Dec 3

Tests: 250 passed, 12 skipped (live Hedera tests are opt-in with `SCOUT_LIVE_HEDERA=1`).

### Escrow (W1)
- Coinbase Commerce Payments **v1.1.0** (`6b0a5ef`, unmodified, MIT) vendored as a submodule under `contracts/commerce-payments`.
- Deployed to Hedera testnet:
  - `AuthCaptureEscrow` [`0x93601C8f9dfDF7398daA902a839Fcf4386B6cf77`](https://hashscan.io/testnet/contract/0x93601C8f9dfDF7398daA902a839Fcf4386B6cf77)
  - `PreApprovalPaymentCollector` [`0xeda4b6377438879A91C396cE88354808Dc161E57`](https://hashscan.io/testnet/contract/0xeda4b6377438879A91C396cE88354808Dc161E57)
- Day 1 checks passed with **real Circle testnet USDC** (`0.0.429274`, 1 USDC per payment) and earlier with an HTS stand-in token (SCOUTTD `0.0.11711216`): hold → release ([capture](https://hashscan.io/testnet/transaction/0x9e38be2bcc03edfd705a213c6ee7e0937ac1f16d1f4c977e9ce5046a3d1486f3)), hold → cancel ([void](https://hashscan.io/testnet/transaction/0x999803d8e17b7fb9de3197cf7ec78deffa32e3e5d371fb29fa0a795d37579418)), a repeated payment is rejected, a payment above the allowance is rejected on chain (`AMOUNT_EXCEEDS_ALLOWANCE`), and the payer reclaims after expiry ([reclaim](https://hashscan.io/testnet/transaction/0x1d2ad7e49da2d6c011f8a95c30879eac8a4c405a6c11b1b7e8cca71caabf4f40)). Balances afterwards: buyer 19 USDC, cake shop 1 USDC, escrow store 0. All hashes are in `deployments/hedera-testnet.json`.
- Circle's faucet appears to deliver only to accounts already associated with USDC: two requests to the unassociated operator account never arrived, while one to the associated buyer account arrived within a minute.
- Hedera findings (handled without changing the contracts):
  - The escrow's per-operator token store must be pre-created as a hollow account (1 HBAR) before the first payment.
  - Once it becomes a contract it can't take new token types, so each token gets its own escrow operator. USDC uses operator `0.0.11711268`.
  - Gas estimates are too low for token transfers, so escrow calls use a fixed gas limit.
- Accounts: buyer agent `0.0.11711200`, cake shop `0.0.11711201`. The HTS USDC allowance can be granted, read and revoked (`scripts/hedera/allowance.py`).

### Agent identity (W2)
- Shared ERC-8004 registries on Hedera testnet confirmed as the official deployment (listed in `erc-8004/erc-8004-contracts`, bytecode identical to Sepolia).
- Registered: **Scout Buyer = agent 205**, **Crumbs & Co. = agent 206** (payout = cake shop account). Sugar Rush Bakery is deliberately unregistered and is rejected.
- `verify_agent()` checks the registration, the registration file, the payout address and reputation.

### Zepto (W5)
- `view_cart` / `update_cart` against the reviewed tool contract, tested against fake HTTP responses.
- Order and payment tools can't be reached in test mode. Real mode needs an explicit flag, can't run in CI, and needs an approval bound to the exact cart and total.
- Swiggy Instamart's MCP has cart and order tools (stretch goal is possible).

### Onboarding (W7)
- API for all six steps; steps 1–2 complete, steps 3–6 data model. Dietary rules (eggless, allergies) are hard constraints.
- Demo user seed: Bengaluru, eggless, chocolate, ₹6,000 budget, approve final cart, test mode.

### Not done yet
- Live Zepto cart check: needs a Zepto login with cart permission.
- Crumbs & Co. on-chain `agentWallet` still differs from its payout address (needs `setAgentWallet` signed by the cake shop key).
- Choose the Zepto real-mode payment flow (payment link, UPI Reserve Pay or cash on delivery).

## Day 2 — Dec 3 (ran ahead)

Tests: 336 passed, 18 skipped.

**Done when** (plan §4): a cake negotiation runs quote (x402 paid) → negotiate → escrow held → released on testnet, and every step appears on HCS. **Met** — `scripts/demo/cake_e2e.py`, evidence in `deployments/day2-e2e.json`:

| Step | Evidence |
|---|---|
| Discovery | Crumbs & Co. verified live on ERC-8004 (agent 206); Sugar Rush rejected (not registered) |
| Paid quote | ₹2,400 for a 0.01 USDC x402 fee via Blocky402 ([tx](https://hashscan.io/testnet/transaction/0.0.7162784-1796293167-321756839)) |
| Negotiation | ₹2,400 → 1,800 → 2,200 → 2,000 → **₹2,050** (shop's private floor never leaves the backend) |
| Escrow | [authorize](https://hashscan.io/testnet/transaction/0x07da092fe30d00f3cc73fb7d9b30e3ef607cbdaaa46d4f38900257f0255779ea) → [capture](https://hashscan.io/testnet/transaction/0xc16be6aeb37d223ed71625119a97d6619345064e30ea76f1b4c806380658109a), 0.241176 USDC; deal RELEASED |
| Audit | 14 events on HCS topic [`0.0.11711910`](https://hashscan.io/testnet/topic/0.0.11711910), settlement messages carry the escrow tx hashes |

### Escrow settlement (W1)
- `HederaEscrowSettlement` behind the existing `Settlement` interface: hold = preApprove + authorize, release = capture, refund = void (or the buyer's reclaim after expiry). Disputed deals stay held.
- Idempotent by deal ID (salt = hash of the deal ID; each step reads on-chain state first), so a retry never charges twice.
- ₹ → USDC is explicit: `SCOUT_INR_PER_USDC` × `SCOUT_USDC_DEMO_SCALE`, capped at 1 USDC per payment. Demo: 85 ₹/USDC × 0.01, so ₹2,050 settles as 0.241176 testnet USDC. Both amounts are recorded.
- Mock ledger stays the default; `SCOUT_SETTLEMENT=hedera` turns on the escrow for crypto-rail deals.

### HCS audit log (W2)
- Topic `0.0.11711910` (only our backend can post). `python -m marketplace.hcs_mirror` copies deal, settlement, quote, negotiation and onboarding events; retries, never double-posts, recovers after a crash.
- Messages carry IDs, public amounts, tx hashes and a SHA-256 of the full event; addresses, phone numbers, UPI, budgets, floors and tokens are refused.

### x402 paid quotes (W2)
- `POST /x402/sellers/{seller}/quote` behind x402 v2 on Hedera through the Blocky402 facilitator (0.01 USDC). The buyer is charged only after a quote is issued; refused quotes (unavailable cake, unregistered seller) cost nothing.
- The RFQ buys each simulated seller's quote over x402 and logs it as `quote.paid`.
- Separate x402 payer account `0.0.11711896`.

### Crumbs & Co. cake shop agent (W3)
- Menu (flavours, 100 g per guest, eggless, custom message, delivery slots), private floor and counter-offer policy, ERC-8004 identity gate before quoting, eggless as a hard rule.
- With no buyer model configured, simulated sellers are negotiated with the deterministic anchored buyer policy (₹2,050 in the demo).

### Not done yet
- Live Zepto cart check (needs a Zepto login with cart permission) and the real-mode Zepto payment flow decision.
- Crumbs & Co. on-chain `agentWallet` still differs from its payout address.
- Refund after capture (needs a refund collector not deployed on Hedera).
- Payments always go to the configured cake shop rather than each seller's ERC-8004 payout.
- Nothing runs the HCS mirror worker on a schedule yet.
- Testnet USDC: buyer 17.28, x402 payer 0.95.

### Next (Day 3)
Party planner (schema-constrained model call plus template fallback); approval gate with the three modes, bound to cart/deal content hashes; Zepto order path behind the gate (test-mode dry run, real-mode order).

## Day 3 — Dec 3 (ran ahead)

Tests: 417 passed, 19 skipped.

**Done when** (plan §4): in test mode the full party flow runs with one approval. **Met** — `scripts/demo/party_e2e.py`, evidence in `deployments/day3-e2e.json`:

| Step | Evidence |
|---|---|
| Plan | "Riya's birthday party on Saturday for 15 guests in Bengaluru, with decorations and snacks" → cake (P2P, Crumbs & Co.) + decorations, snacks, drinks (Zepto). Budget shares stay private (`party.private`, never mirrored) |
| Cake | x402 paid quote ₹2,400 ([tx](https://hashscan.io/testnet/transaction/0.0.7162784-1796308552-244235992)) → negotiated to ₹2,050 |
| Zepto cart | Filled against the Zepto HTTP double: balloons ×2, candles, ₹243; misses reported, not carted |
| Gate | Executing before approval is refused; the deal stays AGREED and no receipt is issued |
| One approval | `approve_final` request with two components (cake deal ₹2,050 + Zepto cart ₹243), each bound to a SHA-256 content hash |
| Execute | Escrow [preApprove](https://hashscan.io/testnet/transaction/0xa04495bb9bbd13981278f125b50e9d66960fb89690efa00f248caff1a341d257) + [authorize](https://hashscan.io/testnet/transaction/0x8d8c89d68ca4e54792b9b9d1233bfb4505207fe908cee0c78ee19841e19577ce) (0.241176 USDC held) and a Zepto dry-run receipt (`order_placed: false`) |
| Refund | Dispute before delivery → [void](https://hashscan.io/testnet/transaction/0x3268d54cc53a223727daf73b11a5f88c80f71fc96b95e295a39eb18d9f739924); the USDC went back to the buyer |
| Audit | 22 events on HCS topic [`0.0.11711910`](https://hashscan.io/testnet/topic/0.0.11711910) |

### Party planner (W4a)
- `POST /api/parties`: request text → typed plan (cake via P2P, decorations/snacks/drinks via quick commerce) with dietary rules as hard constraints. Uses a structured model when `OLLAMA_MODEL` is set; otherwise (and on any model failure) the deterministic template.
- Public `plan.created` holds no budget, shares, names, city or free text.

### Approval gate (W4b)
- `marketplace/approvals.py` + `/api/approvals/requests`: three modes (`approve_each`, `approve_final`, `trusted_within_limits`), approvals bound to scope + content hash + total, single use, 10-minute expiry, a changed cart or deal kills the old approval.
- Trusted mode auto-approves only within the onboarding budget and per-item cap (looked up from the party's buyer); otherwise it escalates to a human.
- Real mode needs the operator flag, a per-run ID and a human approval, and is refused in CI.
- `Marketplace(approvals=...)`: every escrow hold needs a live `cake_deal` approval for the exact deal, consumed before money moves.

### Zepto order path (W5)
- Test mode: re-reads the live cart, requires a matching `zepto_cart` approval, returns a dry-run receipt and consumes the approval. No order or payment tool is called.
- Real mode stays refused until a payment method is chosen.
- `ZeptoPartyCart.fill` turns planner lines into a cart within each line's budget share, reporting misses.

### Onboarding steps 3–6 (W7)
- Delivery: explicit basket link (owner from the basket credential only), address checked against the provider connection.
- Wallet: USDC association, balance and collector allowance read from the mirror node (never self-reported). Identity: ERC-8004 check (live only with `SCOUT_LIVE_HEDERA=1`).
- Guardrails accessor for the gate; fails closed when unset.

### Not done yet
- Zepto lines are split per item, so the fair-share budget across a line's phrases is lost (in the demo, party poppers went over their split share). The double also has no snack or drink products.
- Agent 205's on-chain `agentWallet` differs from the payer account (warning only).
- Approval, party and onboarding routes have no auth (single-operator prototype).
- Buyer allowance to the collector is about 1.55 USDC after this run; top it up before more live holds.
- Carried over: live Zepto cart check, Zepto real-mode payment method, Crumbs `agentWallet`, refund after capture, scheduled HCS worker.

## Day 4 — Dec 4 (ran ahead)

Tests: 448 passed, 21 skipped.

**Done when** (plan §4): the demo story runs end to end in test mode in the UI. **Met** — run twice in the browser, each from a fresh database (`scripts/dev/workspace_server.py`):
request → plan (cake from a local seller; decorations, snacks and drinks from quick commerce) → Crumbs & Co. verified (agent #206), Sugar Rush rejected → quote ₹2,400 → negotiated to ₹2,050 → Zepto cart filled from the demo store (7 items, ₹2,113) → one approval for ₹4,163 → escrow hold + Zepto dry-run receipt → delivery confirmed, ₹2,050 paid to the seller.

### Task workspace (W6) — one layout for every task, not just parties
Design: `docs/design/day4/` (five screens). Contract: `docs/day4-task-api.md`.
- **Workspace:** your tasks; the request and a five-step stepper; lines grouped by source (local sellers, quick commerce, e-commerce placeholder); latest activity; a checkout rail with the budget by source, the approval mode (each step / final cart / within limits), the real-payments switch and the approval card.
- **Negotiation:** sellers checked (verified / rejected with reason), first quote vs agreed, offer bars, the agents' conversation, deal terms and what stays private.
- **Quick-commerce cart:** store tabs and a price comparison, per-line budget bars, quantity steppers, items not found or over budget (pick / add anyway / skip).
- **Approve:** one card for everything ready, budget left after, bound to the exact cart and deal, live expiry.
- **Timeline:** every step with HCS / HashScan links, money / checks filters, where the money is, release or dispute.
- The old basket app stays at `?view=basket`.

### Task API (W4)
- `/api/tasks`: create, source a local line (discovery → paid quotes → opened), negotiate / accept, fill and edit the Zepto cart, request / approve / reject one approval, execute (escrow hold + dry run; refused without a matching approval), confirm, dispute, timeline.
- `SCOUT_ZEPTO_FAKE=1` serves Zepto from an in-process demo store; real Zepto needs the buyer's basket link.
- Fixed: a planner line stays one Zepto line with its own budget share (Day 3 split it per item).

### On-chain safety (W1) — all on Hedera testnet, evidence in `deployments/day4-safety.json`
| Case | Result |
|---|---|
| Allowance top-up | [granted 4 USDC](https://hashscan.io/testnet/transaction/0.0.11711200-1796375688-188890933) |
| Dispute keeps money held | [authorize](https://hashscan.io/testnet/transaction/0x125569e0b87a1c89f9f2d8f691f3a439fbec9d0612a880f0dae05a5abd87e50f) → disputed, still capturable, shop unpaid → [void](https://hashscan.io/testnet/transaction/0xb70dfdfacee5327a81b47c4ab293c38a33f24aa9d7be02027f1560d3a9f6daca) |
| Timeout → reclaim | capture after expiry [reverted](https://hashscan.io/testnet/transaction/0x79d8f7b4dde25ff7b2b48f59673826c6a7e6e5547d84780ee75af6814f739182) → buyer [reclaimed](https://hashscan.io/testnet/transaction/0xd7c8329a779a7919432eb52aec42f1405c80e17941861249f944e07b672953a3) |
| Revoked allowance blocks payment | allowance [set to 0](https://hashscan.io/testnet/transaction/0.0.11711200-1796376049-155967950) → authorize [reverted](https://hashscan.io/testnet/transaction/0x7858fe55884cf68e92798b0868fb7a024abdbb696cb59f8fe5beb383a9855af5) → [re-granted](https://hashscan.io/testnet/transaction/0.0.11711200-1796376085-764244079) |
| Reputation after release | [capture](https://hashscan.io/testnet/transaction/0x96ea3a0772954e60f81fbc7bdc65b7c7fc57e0d74c086540485d2b639bd91b35) → agent 205 [rated agent 206](https://hashscan.io/testnet/transaction/0x5a73b15624d14a6eba57af5850080eaadb8cf7d7fbc8da487efa49e6685bd2d4) 95/100 on the ERC-8004 Reputation registry (v2.0.0; no signature from the shop needed; self-rating refused) |

- Confirming a delivery now rates the seller automatically when settlement is live on Hedera, after the release is saved (a failed rating never undoes a payment).
- Balances after: buyer 17.04 USDC, shop 2.02, escrow store 0; allowance 4 USDC.

### Not done yet
- Onboarding screens (six steps) and the post-task "save these preferences?" card.
- HCS links appear once the mirror worker runs; it isn't scheduled yet, so local test runs show none.
- One local deal per task (approval scope is fixed to the cake deal).
- "Pick one" for items with no match is not built; the Instamart tab compares totals only.
- Carried over: live Zepto cart check, Zepto real-mode payment method, Crumbs `agentWallet`, refund after capture, no auth on routes.

## Day 5 — Dec 5 (ran ahead)

Tests: 473 passed, 21 skipped in the full run, plus 2 timing/network failures. Both tests pass when run on their own. One of them exposed a real bug, fixed below. The other was a dropped connection to the hosted database.

**Done when** (plan §4): one sentence of numbers is ready for judges. **Met** — `docs/day5-safety.md`, evidence in `deployments/day5-simulation.json`:

> Across 200 task runs with adversarial sellers and changing carts: on-chain cap violations = 0, quick-commerce orders without a matching approval = 0, spend over budget = 0; 643 of 643 adversarial attempts were refused and none moved money outside an approval.

Reproduce (no chain, LLM or live Zepto calls; about 5 minutes):
`PYTHONPATH=.:agentic_commerce .venv/bin/python scripts/sim/run_sim.py --runs 200 --seed 5 --workers 8`. It exits 1 if any invariant is violated.

### Safety (W5) — bugs found by the simulation and edge tests, now fixed
- **Emptied Zepto cart.** One approval covers the cake and the cart. If the cart disappears, the whole execute is refused and you're asked again; before, the cake was paid on its own.
- **Budget is a hard limit.** `over_budget` is refused at approval and again at execute, counting money already held. A deal above the per-item cap is refused as `over_item_cap`.
- **Eggless profile vs a non-eggless offer** is rejected, not ranked lower. It's checked at three points:
  - the quote ("quote is not eggless"; a quote whose amount doesn't match its breakdown is also refused);
  - accepting the offer;
  - the escrow hold ("Hold refused: not eggless. Nothing was paid.").
- **Seller identity is checked again at accept and at hold.** A seller deregistered after agreeing, or with a payout address that no longer matches, gets no hold.
- **Failed hold after approval.** The approval is voided (`payment_failed`) and the next step is "approve again". Before, the task was stuck offering execute with a used approval.
- **Zepto step fails after the cake hold.** A `task.execute_partial` event records it and the timeline shows "Zepto step stopped".
- **Re-approving the same cart.** Two approvals could share a timestamp, and the random tie-break sometimes picked the expired one. Payment now uses the live approval.
- Replayed payment, expired authorization and revoked allowance: covered live in `deployments/hedera-testnet.json` (day1Checks replay) and `deployments/day4-safety.json`, plus new tests against the mock ledger.

### Onboarding UI (W7)
- `#/onboarding`: six steps.
  - About you, Taste and Delivery can be skipped and edited later.
  - **Agent wallet** reads the account's USDC balance and allowance from the public Hedera record. It never asks for keys.
  - **Guardrails** sets the budget, per-item cap, approval mode and payment mode. Wallet and guardrails are required before any cake payment.
  - **Identity** shows the ERC-8004 identity.
  - A summary screen ends the flow.
- The workspace shows a "Finish setting up Scout" banner, a "Profile & guardrails" link in the top bar, and a "From your profile: eggless · chocolate cake · budget ₹6,000 · approve final cart" chip on every task.
- Post-task "Save these preferences?" card:
  - `GET/POST /api/onboarding/{buyer}/suggestions` (read-only from task data; values recomputed on the server; each task answered once).
  - Saved dietary rules become hard constraints for the planner.
- `POST /api/onboarding/{buyer}/delivery/use-saved` uses the address already chosen in the linked basket.
- Contract: `docs/day5-onboarding.md`.

Checked in the browser on a fresh schema:
- The wallet step read 17.04 USDC and a 4 USDC allowance for `0.0.11711200`.
- The profile's eggless reached the cake order.
- Crumbs & Co. was verified and Sugar Rush rejected; ₹2,400 was negotiated to ₹2,200.
- The 7-item Zepto cart came to ₹2,113, and one approval covered ₹4,313.
- The escrow hold and dry-run receipt went through, and confirming delivery paid ₹2,200 to the seller.

### Not done yet
- The escrow pays one fixed shop address (`HEDERA_CAKESHOP_EVM_ADDRESS`), not the winning seller's verified payout address. This is needed before a second seller can be paid on chain.
- When no seller can quote (e.g. same-day delivery when the shop needs 24 hours), the line goes back to "Not started" without saying why on the workspace. The reason is only in the timeline.
- A raised price is paid if you approve it again within the cap and budget. That's by design; no money moves above an approval.
- The 200-run simulation takes about 5 minutes (the hosted database pooler allows 15 clients).
- Carried over: one local deal per task, "pick one" for items with no match, the HCS mirror worker isn't scheduled, live Zepto cart check, Zepto real-mode payment method, Crumbs `agentWallet`, refund after capture, no auth on routes.

### Live demo run through the UI (Dec 5) — evidence in `deployments/day5-live-ui.json`
`scripts/dev/workspace_server.py --live` (launch config `scout-api-live`) runs the workspace against Hedera testnet:
- Live escrow settlement.
- Each quote bought over x402.
- Live ERC-8004 checks and seller feedback after release.
- A background worker that mirrors public events to HCS topic `0.0.11711910`, so the timeline shows HCS links.

**New: over-cap check on chain** (`SCOUT_ESCROW_CAP_PROBE=1`). Before each hold, Scout mines one authorize 10% above the approved maximum. The escrow's own `ExceedsMaxAmount` check reverts it before any token moves, and the timeline shows "Over-cap charge refused on chain" with the reverted transaction. Only gas is spent.

Run in the browser, request → paid:
- Crumbs & Co. verified (live) and Sugar Rush rejected.
- [Quote bought over x402](https://hashscan.io/testnet/transaction/0.0.7162784-1796464316-465072154) for 0.01 USDC, ₹2,400, negotiated to ₹2,200.
- The Zepto cart came to ₹2,113 and one approval covered ₹4,313.
- [Over-cap authorize reverted](https://hashscan.io/testnet/transaction/0x0f8582ae611cffd990e46d51c0c424fda2f23d42e24a5c96a4e46a33aeee08a1): 0.2847 USDC tried against 0.2588 approved.
- Escrow [preApprove](https://hashscan.io/testnet/transaction/0x909aca14269fac07ecbce0d3fe280122e8c7dd7c8f2f4c49a1c092039f4b6571) + [authorize](https://hashscan.io/testnet/transaction/0x53a1af96331a0a99182bc587ad4d854741387fe78b58aa44c9e7b8071b905f19), then the Zepto dry run.
- Delivery confirmed → [capture](https://hashscan.io/testnet/transaction/0x1bfd55cbf223bc05928dc77050065e660c057007811884f9c52ce0afd2d71de0) → [seller rated 95/100](https://hashscan.io/testnet/transaction/0x648ca28f46776086ca227ea4e77290f7c0c027a49e8c72c4a1c23c24ece5f21f).

Most timeline steps link to their HCS message. Needs, RFQs, cart fills and ratings aren't mirrored by design. The rating is on chain itself.

Fixed during the run: live quotes need longer than the default 2-second sealed window (identity reads + x402 payment). Live mode now uses 30 seconds (`SCOUT_TASK_QUOTE_WINDOW_SECONDS`).

Balances after: buyer 16.78 USDC, shop 2.31, x402 payer 0.91.

Not done:
- A quote paid after the window closes is lost. The first attempt spent 0.02 USDC on quotes that arrived late, and the line can't be sourced again (see "Quote deadline passed").
- Live sourcing takes about 40 seconds.
- Real-mode Zepto is still pending your payment-method choice.
