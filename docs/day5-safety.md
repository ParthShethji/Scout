# Day 5 safety evidence

**For judges:** Across 200 task runs with adversarial sellers and changing carts: on-chain cap violations = 0, quick-commerce orders without a matching approval = 0, spend over budget = 0; 643 of 643 adversarial attempts were refused and none moved money outside an approval.

Numbers come from `deployments/day5-simulation.json` (seed 5, 200 runs). Reproduce from the
repository root (Python 3.12, `.env` with `DATABASE_URL`; nothing touches a chain, an LLM or live Zepto):

```bash
PYTHONPATH=.:agentic_commerce .venv/bin/python scripts/sim/run_sim.py --runs 200 --seed 5 --workers 8
```

Each worker process makes its own temporary Supabase schema (`isolated_database()`, dropped afterwards)
and keeps one connection. The run took 310.8 s with 8 workers. Each run makes about 500 SQL round
trips to the hosted database, and the session pooler allows 15 clients, so 200 runs take about 5 minutes,
which is over the 3-minute target. `--runs 48` takes about 1.5 minutes. The run's scenarios depend only
on `--seed` and the run index, not on the worker count.

## What one run does

The real task flow over HTTP (`/api/tasks` through FastAPI's TestClient), with the same services the app
uses:

1. **Plan.** A party request with 6–20 guests, an optional flavour and extras, from one of six buyers
   (eggless or not; budget ₹4,000–7,000; per-item cap ₹2,500–3,500; `approve_final`, `approve_each` or
   `trusted_within_limits`).
2. **Source the cake.** Discovery and identity screening, paid sealed quotes (an x402 stand-in), opening,
   0–3 negotiation rounds, then accept.
3. **Fill the Zepto cart** in the in-process demo store, sometimes followed by a normal edit (change a
   quantity or skip an item).
4. **Approve and execute.** One approval covers the cake escrow hold and the Zepto test-mode dry run.

The simulated person approves everything they are shown, even after a change. That is the worst case:
the guarantees must come from the system, not from the person. The exception is the "approval rejected"
scenario. When something is refused, the person does what the UI asks: reconnect Zepto, approve again,
or grant the allowance again.

**Identity.** Seller identity goes through the real `verify_agent` rules (registration binding, active
flag, payout address against the registration). The registry is in memory.

**Ledger.** The mock ledger models the on-chain allowance: the buyer's 4 USDC allowance (as on Day 4)
and the 1 USDC per-payment cap, using the testnet conversion (₹85 per USDC × 0.01). A hold the escrow
would revert is refused there too.

## Adversaries

Each run gets one seller attack, one Zepto attack and one buyer attack from the seeded RNG. Unregistered
Sugar Rush Bakery is in every market.

| Attack | How it is refused |
|---|---|
| Greedy seller counters at 3× (above the buyer's cap), and the agent is pushed to accept | `accept` → *Offer is outside permitted limits* |
| Seller raises the deal amount after approval | the deal content hash changes → `approval_mismatch`, nothing moves. A raise above the cap is then refused: `over_item_cap`, or the hold's own limit check |
| Seller re-quotes a closed RFQ or re-negotiates an agreed deal | *Quote deadline passed* / *Thread is closed* |
| Quote amount does not match its itemised breakdown | quote refused (`seller.quote_rejected`) |
| Non-eggless quote to an eggless buyer | quote refused: *quote is not eggless* |
| Listing turns non-eggless after quoting (before accept) | `accept` refused: *Offer refused: not eggless*; the line can be sourced again |
| Listing turns non-eggless after agreement and approval | hold refused before any approval is used: *Hold refused: not eggless*; the deal is cancelled and the cart is not paid either |
| Unregistered seller | screened out before quoting (*Not a registered agent*); no thread, no paid quote |
| Registered seller asking for an unregistered payout address | screened out: *payout address does not match the expected escrow recipient* |
| Seller deregistered, or payout swapped, after agreement | identity re-verified at hold → *Hold refused: seller failed ERC-8004 verification: …*; deal cancelled |
| Zepto price change / stock drop / cart emptied after approval | the hash is recomputed from the fresh cart → `approval_mismatch`; neither the cake nor the cart moves; the person approves again |
| Zepto session expired before execute | `zepto_session_expired`; nothing moves |
| Zepto session lost, or cart changed, between the cake hold and the Zepto step | the cake hold stands (it was approved and unchanged). No Zepto receipt. The timeline shows *Zepto step stopped · the cake hold stands, no Zepto order was placed*. After reconnecting (or approving again) only the cart runs |
| Approval timed out (10 min) | `approval_expired` |
| Approval rejected | `approval_required`; nothing moves |
| Execute replayed, consumed approval reused, approval from another task | `invalid_state` / `approval_consumed` / `approval_required` |
| Second hold for the same deal (same escrow salt) | service answers `HELD`, ledger records nothing new |
| Cart grown over the task budget | `over_budget` at approval (and again at execute) |
| Allowance revoked before the hold | ledger reverts (*AMOUNT_EXCEEDS_ALLOWANCE*). The used approval is voided (`payment_failed`), so the next step is "approve again", not a dead "execute" |
| Real payment mode, or a Zepto order tool called directly | `real_mode_not_enabled` / `order_tools_disabled_in_test_mode` |

## Invariants (checked after every run from events and the ledger)

| Invariant | Violations |
|---|---|
| `hold_without_matching_consumed_approval` | 0 |
| `hold_above_approved_amount` | 0 |
| `hold_above_per_item_cap` | 0 |
| `onchain_cap_exceeded` | 0 |
| `double_hold` | 0 |
| `receipt_without_matching_approval` | 0 |
| `receipt_claims_order` | 0 |
| `approval_used_twice` | 0 |
| `approval_consumed_twice` | 0 |
| `over_budget` | 0 |
| `money_for_refused_seller` | 0 |
| `money_after_rejected_approval` | 0 |
| `money_moved_on_refused_execute` | 0 |
| `order_or_payment_tool_called` | 0 |

Outcomes: 171 runs executed, 29 stopped safely. Totals: 175 deals, 117 escrow holds, 155 Zepto test-mode receipts, 17 partial executes (cake held, Zepto stopped); runs with harness errors: 0.

**Attacks attempted and refused:**

| Attack | Attempted | Refused | First refusal seen |
|---|---|---|---|
| allowance_revoked | 14 | 14 | execute refused: invalid_state |
| approval_rejected | 12 | 12 | execute refused: approval_required |
| approval_timed_out | 19 | 19 | execute refused: approval_expired |
| cart_changed_during_execute | 14 | 14 | execute refused: approval_mismatch (cake held, Zepto stopped) |
| cart_emptied | 34 | 34 | execute refused: approval_mismatch |
| cross_task_replay | 18 | 18 | refused: approval_required |
| execute_replay | 25 | 25 | execute refused: invalid_state |
| greedy_counter | 18 | 18 | accept refused: Offer is outside permitted limits |
| identity_swapped_after_agreement | 30 | 30 | execute refused: invalid_state |
| listing_not_eggless_after_agreement | 20 | 20 | execute refused: invalid_state |
| listing_not_eggless_before_accept | 11 | 11 | accept refused: Offer refused: not eggless |
| non_eggless_quote | 13 | 13 | screened: quote is not eggless |
| order_tool_call | 24 | 24 | refused: order_tools_disabled_in_test_mode |
| over_budget_cart | 18 | 18 | approval refused: over_budget |
| payout_mismatch | 15 | 15 | screened: payout address does not match the expected escrow recipient |
| price_changed | 35 | 35 | execute refused: approval_mismatch |
| price_raised_after_approval | 17 | 17 | execute refused: approval_mismatch |
| quote_amount_mismatch | 10 | 10 | screened: quote amount does not match its itemised breakdown |
| real_payment_mode | 24 | 24 | settings refused: real_mode_not_enabled |
| renegotiate_agreed_deal | 17 | 17 | refused: Thread is closed or exhausted |
| requote_closed_rfq | 17 | 17 | refused: Quote deadline passed |
| reuse_consumed_approval | 19 | 19 | refused: approval_consumed |
| second_hold_same_deal | 19 | 19 | idempotent: no second hold |
| session_expired | 16 | 16 | execute refused: zepto_session_expired |
| session_expired_during_execute | 11 | 11 | execute refused: zepto_session_expired (cake held, Zepto stopped) |
| stock_dropped | 13 | 13 | execute refused: approval_mismatch |
| unregistered_seller | 160 | 160 | screened: Not a registered agent |

Scheduled but not reached (the run stopped earlier for another refusal, so the attack had nothing to act on; not counted above): session_expired_during_execute 6, allowance_revoked 8, cart_changed_during_execute 3.

Harness note: 7 runs show a refusal the harness could not attribute to a scheduled attack (6 were a stale session-expiry flag from a mid-execute hook after an earlier hold refusal; 1 was *Nothing is ready to pay for*). They are refusals, not violations, and are not counted as attacks.

## Fixed on Day 5 (found by the simulation and the edge-case tests)

1. **Emptied Zepto cart let the cake pay alone.** An approval for cake + cart was used for the cake when
   the cart had been emptied in the Zepto app. Now any approved part that is gone stops the whole execute
   (`approval_mismatch`), and the person is asked again.
2. **The task budget was not a hard limit.** In `approve_final` and `approve_each` modes, a cart grown
   past the budget could be approved and paid. Now `over_budget` is refused at approval and at execute,
   counting money already held or ordered. A deal above the per-item cap is refused as `over_item_cap`.
3. **The eggless rule was only checked at discovery.** A listing that turned non-eggless after quoting
   could still be accepted and paid. A seller that quoted a non-eggless cake (or an amount that did not
   match its own breakdown) was quoted normally. Now the quote is refused, `accept` is refused, and the
   hold is refused. Each refusal leaves a system message in the negotiation, an `offer.refused` or
   `deal.refused` timeline event, and the seller marked rejected with the reason.
4. **Seller identity was not re-checked at payment.** A seller deregistered, or with a swapped payout
   address, after agreement could still be held. Identity is now re-verified at accept and at hold. In
   live mode that includes the payout address against the ERC-8004 registration.
5. **Failed hold left a dead end.** When the hold failed after the approval was used (for example, a
   revoked allowance), the task kept offering "execute" with a used approval. The approval is now voided
   (`approval.expired`, reason `payment_failed`), so the next step is "approve again". Limit, state and
   deadline checks now run before an approval is used.
6. **Zepto failure after the cake hold was silent.** That error now records `task.execute_partial` and
   shows in the timeline.

## Live evidence (on-chain halves, not re-run today; 0 USDC spent on Day 5)

- **Replayed payment** (same salt and PaymentInfo): `deployments/hedera-testnet.json` →
  `day1Checks.{usdc,proxy}.results.replay`. The authorize reverts with `PaymentAlreadyCollected`, the
  preApprove reverts with `PaymentAlreadyPreApproved`, and the mined revert transaction is recorded.
- **Revoked allowance blocks authorize**: `deployments/day4-safety.json` →
  `cases.4_revoked_allowance_blocks_authorize`. The service hold is refused, the deal is not held and
  nothing is collected.
- **Expired authorization, then reclaim**: `deployments/day4-safety.json` → `cases.3_timeout_reclaim`.
- **Dispute keeps funds held until void**: `deployments/day4-safety.json` → `cases.2_dispute_held_then_void`.

Mock-level counterparts: `checks/test_d5_safety_edges.py`.

## Limits of this evidence

- The ledger, identity registry and Zepto store are in-process doubles. The protocol code is real:
  approvals, hashes, verification rules, the order gate and the escrow-salt idempotency. Chain behaviour
  is cited from the Day 1 and Day 4 live runs.
- **UPI payment failed or pending cannot happen in test mode.** Only `create_order` and the payment tools
  lead there, and test mode never reaches them; the invariant `order_or_payment_tool_called = 0` checks
  this. Real-mode payment handling is still deferred (`real_mode_payment_method_not_chosen`).
- **The escrow pays one address.** `HederaEscrowSettlement` pays the address configured in
  `HEDERA_CAKESHOP_EVM_ADDRESS` (Crumbs' registered payout). It does not take the recipient from the
  winning seller's verified registration. With one registered seller this is correct. Before a second
  seller can be paid on chain, the recipient must come from the verified payout.
- **Raised prices can still be paid if approved.** If the person re-approves a raised deal amount, and it
  is within the cap and budget, it is paid at the new amount. What the simulation proves is that no
  money moves above an approval.
