# Scout Autopilot + Browser-Check Fixes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A task runs end to end with no clicks. Agents source, negotiate agent-to-agent, fill carts and pay within the buyer's limits, or ask once. The buyer then gets "Done, here's what I bought". This plan also fixes the bugs found in the 2026-12-12 browser check.

**Architecture:**
- A new `Autopilot` drives the existing `TaskService` steps (`source`, `negotiate`, `accept`, `fill`, `request_approval`, `execute`) in one background worker per server.
- Buyer and seller agent turns are exposed as A2A-format messages with agent cards, in process. There is no networked A2A server.
- Auto-pay reuses the existing `trusted_within_limits` approval mode, which already issues `POLICY_APPROVER` grants under `auto_approve_under_paise`. Otherwise one human approval resumes the run.

**Tech Stack:** Python 3.12, FastAPI, psycopg/Supabase, Groq `openai/gpt-oss-20b`, Stripe sandbox (`stripe==17.1.0`), React/Vite.

**Spec:** `docs/superpowers/specs/2026-12-11-scout-stripe-design.md`, plus the design the user approved on 2026-12-12, recorded below.

### Design approved 2026-12-12 (user's words: "all should be done with agent itself and we just get the final thing")

1. The buyer types a request. Planning, sourcing every local line, agent-to-agent negotiation, and filling the quick-commerce and online carts all run automatically.
2. The negotiation is LLM buyer agent vs LLM seller agent, with no human turns. It ends on agreement, walk-away, or the round limit.
3. Within limits (`trusted_within_limits` and under `auto_approve_under_paise`, the caps and the merchant rules), Scout pays by itself.
4. Otherwise the buyer sees one approval card. Approving pays immediately.
5. The run ends with a "Done" report listing what was bought (item, merchant, price), what was skipped and why, and the total.
6. The transcripts stay readable but need no clicks. Messages are A2A-shaped (agent cards plus Message parts).

## Global Constraints

- The model never sees budgets, caps, guardrails, seller floors, card data or the credit balance. The backend checks them, and keeps checking them inside the charge transaction.
- Real store orders (`payment_mode == 'real'`) always need a fresh human approval. Autopilot never auto-pays them. The gated L2 Zepto order is not part of this plan. Never call complete_checkout or any order tool.
- Stripe: test keys only (`sk_test_`). Indian charges carry a `description`. Use `allowed_payment_method_types`, never `payment_method_types`. Stripe search is unavailable in India, so use list calls.
- One PaymentIntent per approval id. A retry never creates a second charge.
- Every negotiation round still goes through `_gate(buyer, 'consumer_negotiation')` and is metered. Out of credits stops the run with the existing out-of-credits message.
- Timeline and warning text are fixed sentences. Never put exception text or counterparty text into them.
- Tests: `PYTHONPATH=.:agentic_commerce .venv/bin/python -m pytest -q -p no:cacheprovider <files>`. Do not pass `--timeout`. Never run two DB-heavy processes at once (15-client pool).
- Simulation: 10 runs per change, 50 for the final check, never 200.
- Commit messages end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Push only when the user says so.

## Review Focus

1. **The buyer walks away on every seller** (all asks are above the ceiling). The run must finish with the line under "skipped: no seller within your limits", not hang or charge.
2. **The server restarts mid-run.** A task stuck in `running` must resume or be markable as failed on the next start, never left spinning. Test it in Task A2.
3. **Credits run out mid-negotiation.** Expect a `task.autopilot_stopped` event with reason `out_of_credits`, and no payment. Test it in Task A2.
4. **The human approves after the approval expired.** Expect a fresh approval request and one card, never a crash or a generic error. Test it in Task A3.
5. **The planner returns zero local lines** (groceries only). Autopilot skips sourcing and goes straight to fill, approval and pay. Test it in Task A2.

---

## File Structure

| File | Responsibility |
|---|---|
| `marketplace/autopilot.py` (new) | `Autopilot`: runs one task's steps in order, records progress events, writes the final report |
| `marketplace/agents/a2a.py` (new) | A2A agent cards and conversion of a negotiation thread into A2A Messages |
| `marketplace/tasks.py` | Fix the budget view; resume the run after approval; `summary` in the view |
| `marketplace/tasks_api.py` | Start the autopilot on create, the A2A transcript route, the agent card route, structured errors |
| `marketplace/agents/negotiators.py` | Buyer text matches its bid; a bid at or above the ask becomes an accept |
| `marketplace/service.py` | `negotiate` turns a buyer accept into `accept` |
| `marketplace/payments/billing.py` | Copy card billing details onto the customer when setup completes |
| `frontend/src/workspace/*` | Autopilot progress, one approval card, Done report, read-only transcript, real error text, badge and alert fixes |
| `checks/test_autopilot.py`, `checks/test_a2a.py` (new), and existing check files | Tests |

---

## Part 1: Fixes from the browser check

### Task F1: Payment retry paths have tests (already shipped in code)

**Files:** Test: `checks/test_s_wallet.py`; Modify: `checks/_fake_stripe.py`

**Interfaces:** Consumes the `StripeAgentWallet.pay(...)` behaviour shipped on 2026-12-12:
- `card_for` copies the customer name and address onto a card that has no billing address;
- a pending PI in `requires_payment_method` is re-confirmed with `off_session=True`;
- an `IdempotencyError` with `http_status == 400` and no stored row is handled by listing the customer's PIs, matching `metadata.approval_id`, recording `pi:{approval_id}`, then settling.

- [ ] **Step 1:** Extend `FakeStripe` with `payment_methods.retrieve/update`, `payment_intents.confirm` and `payment_intents.list(customer=…)`. Each records the call in `calls_for(...)`.
- [ ] **Step 2: Write the tests**
```python
def test_card_gets_customer_billing_details_before_charge(env): ...
    # customer has name+address, card has none -> payment_methods.update called once with both; PI created
def test_failed_pi_is_reconfirmed_not_recreated(env): ...
    # pi:{approval} row exists, fake PI status requires_payment_method -> confirm called once, no second create,
    # status succeeded after confirm; payment row 'succeeded'
def test_unrecorded_pi_found_by_approval_id(env): ...
    # create raises IdempotencyError(http_status=400); list returns PI with metadata approval_id -> pi: row written,
    # confirm called, one payment row; amount or customer mismatch -> ValueError('payment in progress')
def test_in_flight_409_still_reports_in_progress(env): ...  # existing behaviour kept
```
- [ ] **Step 3:** Run `checks/test_s_wallet.py`. Expected: all pass.
- [ ] **Step 4:** Commit with "Wallet: tests for billing copy, PI re-confirm and unrecorded-PI recovery".

### Task F2: Onboarding card form collects name and address

**Files:** Modify: `frontend/src/workspace/OnboardingSteps.tsx` (card step), `marketplace/payments/billing.py` (`StripePaymentSetup`); Test: `checks/test_s_billing.py`

**Interfaces:** Produces `StripePaymentSetup.attach_default(customer_id: str, payment_method_id: str) -> None`. Find the method that currently sets `invoice_settings.default_payment_method` and extend it. When the card's `billing_details` has a name and an `address.line1`, it also calls `customers.update(customer_id, {'name': …, 'address': …})`.

- [ ] **Step 1: Test** `test_card_billing_details_copied_to_customer`. A fake card with billing name and address leads to `customers.update` with exactly those fields. A card without them makes no update call.
- [ ] **Step 2:** Implement it. Run `checks/test_s_billing.py`. Expected: pass.
- [ ] **Step 3: Frontend.** Add Stripe's `AddressElement` with `mode: 'billing'`, default country `IN`, under the card element. Pass it through `confirmSetup` / `confirmCardSetup`. Then run `npm --prefix frontend run build`. Expected: the build succeeds.
- [ ] **Step 4:** Commit.

### Task F3: Negotiation honesty

**Files:** Modify: `marketplace/agents/negotiators.py` (`GrokBuyerNegotiator.propose`), `marketplace/service.py:313-378` (`negotiate`); Test: `checks/test_g_negotiators.py`, `checks/test_marketplace.py`

**Interfaces:** Produces `MessageProposal.accept: bool = False`.

- [ ] **Step 1: Tests**
```python
def test_buyer_text_names_its_actual_bid():
    # model text says "₹1,400" but returns price 135000 -> proposal.text contains "₹1,350" and not "₹1,400"
def test_bid_at_or_above_ask_is_an_accept():
    # current ask 139000, model bid 140000 -> proposal.accept is True, proposal.offer.price == 139000
def test_market_accepts_when_buyer_accepts(market):
    # buyer double returns accept=True -> thread becomes a deal at the current ask, no counter message
```
- [ ] **Step 2:** Implement it.
  - Buyer: after the bid is clamped, every rupee amount in the text is replaced with `rupees(bid)`, using the existing `rupees` helper.
  - If `bid >= current.price`, return `MessageProposal(accept=True, offer=current, text=f'Deal at {rupees(current.price)}.')`.
  - Market: when `proposal.accept` is set and `_valid` passes, call `self.accept(thread_id)` after the turn is written, and return `{'accepted': True, ...}`.
- [ ] **Step 3:** Run `checks/test_g_negotiators.py checks/test_marketplace.py`. Expected: pass.
- [ ] **Step 4:** Commit.

### Task F4: Structured payment and approval errors

**Files:** Modify: `marketplace/tasks.py` (`_pay_deal`, `_v2_execute`), `marketplace/tasks_api.py:call`, `frontend/src/workspace/api.ts`; Test: `checks/test_i_task_flow.py`

**Interfaces:**
- `TaskError('payment_failed', PAYMENT_FAILED, 402)` with `PAYMENT_FAILED = 'The payment did not go through; nothing was charged. Try again.'`;
- an expired approval raises `TaskError('approval_expired', 'The approval expired; approve again', 409)` (the message exists at `tasks.py:90`);
- the frontend shows `detail.message` whenever the response has one.

- [ ] **Step 1: Tests.**
  - A wallet double raising `stripe.InvalidRequestError` during the hold gives HTTP 402 with code `payment_failed`, not a 500.
  - Executing with an expired approval gives 409 with code `approval_expired`.
- [ ] **Step 2:** Implement it. In `_pay_deal`, catch `stripe.StripeError` and `ValueError` from the hold. Void the approval (this already happens) and raise `payment_failed`.
- [ ] **Step 3:** Frontend. `api.ts` throws `Error(detail.message)` for any `{detail:{message}}` body. The banner shows that text instead of "That step isn't available right now". Build.
- [ ] **Step 4:** Commit.

### Task F5: View fixes (budget, badge, stale alert)

**Files:** Modify: `marketplace/tasks.py:1130-1139` (`_v2_local_view`, `_v2_view`), `frontend/src/workspace/Negotiation.tsx`, `frontend/src/workspace/Workspace.tsx`; Test: `checks/test_i_task_flow.py`

- [ ] **Step 1: Tests.**
  - A planned party with a ₹6,000 budget gives `view['budget']['total_paise'] == 600000`, not the monthly cap.
  - A local line's `budget_share_paise` equals the planner's line share; it's never hardcoded to 0.
  - `negotiator` is `None` until a `NEGOTIATED_KIND` event exists.
- [ ] **Step 2:** Implement it.
  - Use the plan's own budget and line share. Fall back to `per_order_cap_paise` only when the plan has no budget.
  - Read the badge from the latest `NEGOTIATED_KIND` event.
- [ ] **Step 3:** Frontend.
  - Hide the badge when `negotiator` is null.
  - Clear any error banner on the next successful action response.
  - Build.
- [ ] **Step 4:** Commit.

---

## Part 2: Autopilot

### Task A1: A2A agent cards and transcripts

**Files:** Create: `marketplace/agents/a2a.py`; Modify: `marketplace/tasks_api.py`; Test: `checks/test_a2a.py`

**Interfaces (Produces):**
```python
def agent_card(agent_id: str, name: str, role: Literal['buyer','seller'], skills: list[str]) -> dict
    # {'protocolVersion': '0.3', 'name', 'description', 'url': f'/api/agents/{agent_id}/card',
    #  'skills': [{'id','name'}], 'capabilities': {'streaming': False}, 'role'}
def thread_as_a2a(db, thread_id: str) -> dict
    # {'contextId': thread_id, 'agents': {'buyer': card, 'seller': card},
    #  'messages': [{'kind':'message','messageId','contextId','role':'user'|'agent',
    #                'parts':[{'kind':'text','text'}, {'kind':'data','data':{'offer':{'price_paise','currency':'INR'}}}]}]}
```
Buyer messages get `role` `'user'` and seller messages get `'agent'`, following A2A's client/server roles. Blocked counters ("Proposed counter blocked by policy.") keep their fixed text and carry no data part.

Routes:
- `GET /api/tasks/{task_id}/lines/{line_id}/a2a` (owner only) returns `thread_as_a2a(...)`;
- `GET /api/agents/{agent_id}/card` returns the public card. Seller cards come from public listing fields only; never floors.

- [ ] **Step 1: Tests.**
  - A thread with 3 messages gives 3 A2A messages, in order, with the roles above and prices as data parts.
  - No message or card contains `floor`, `min_price`, `cap` or `budget` keys.
  - The route returns 404 for another buyer's task.
- [ ] **Step 2:** Implement it. Run `checks/test_a2a.py`. Expected: pass.
- [ ] **Step 3:** Commit.

### Task A2: The Autopilot run

**Files:** Create: `marketplace/autopilot.py`; Modify: `marketplace/tasks_api.py` (start on create), `scripts/dev/workspace_server.py`; Test: `checks/test_autopilot.py`

**Interfaces:**
- Consumes these `TaskService` methods: `view`, `source(task_id, line_id)`, `negotiate`, `accept`, `negotiation`, `fill(task_id, provider)`, `request_approval`, `execute`.
- Produces:
```python
class Autopilot:
    def __init__(self, tasks: TaskService, db, clock): ...
    def run(self, task_id: str) -> dict        # synchronous; returns the final view
    def start(self, task_id: str) -> None      # submits run() to a single-worker ThreadPoolExecutor
    def resume_stuck(self) -> int              # on server start: tasks with autopilot.started and no end event -> autopilot.stopped(reason='restart')
# events (aggregate = task_id): 'autopilot.started', 'autopilot.step' {'step','line_id'?},
#   'autopilot.awaiting_approval', 'autopilot.done' {'summary'}, 'autopilot.stopped' {'reason'}
# reasons: 'out_of_credits' | 'over_limits' | 'payment_failed' | 'restart' | 'error'
```

**Run order:**
1. For each local line: call `source`.
2. Negotiate the line until one of these ends it:
   - a deal exists;
   - the buyer walked away;
   - the thread is `EXHAUSTED`;
   - the guardrail `max_negotiation_rounds` is reached.
3. If the thread is still open and not walked away, call `accept`, but only if the market's `is_acceptable` says yes.
4. If the buyer walked away, record the line as skipped with reason `no_seller_within_limits`.
5. For each store group: call `fill` with the provider the planner chose.
6. Call `request_approval`.
   - If the approval is auto-issued (`approved_by == POLICY_APPROVER`) and `payment_mode == 'test'`, call `execute`, then `autopilot.done`.
   - Otherwise emit `autopilot.awaiting_approval` and return.
7. `TaskError` codes map to stop reasons: `out_of_credits`, `over_limits`, `payment_refused` (stops as `payment_failed`). Anything else stops with `error`, logged without text in the event.

**Summary shape (also returned by `view` as `summary`):**
```python
{'bought': [{'title', 'merchant', 'amount_paise', 'kind': 'deal'|'store'}],
 'skipped': [{'title', 'reason'}], 'total_paise': int, 'charged_by': 'stripe_sandbox'}
```

**Start:**
- `POST /api/tasks` calls `autopilot.start(task_id)` when `SCOUT_AUTOPILOT` is not `'0'` and the task is v2.
- The server calls `resume_stuck()` once at startup.

- [ ] **Step 1: Tests** (fakes: the existing in-process sellers, a rules LLM double, a fake wallet)
```python
def test_party_runs_to_done_without_clicks(env)       # trusted mode, under caps -> autopilot.done, cake paid, store cart paid, summary lists both
def test_over_auto_limit_waits_for_one_approval(env)  # approve_final -> autopilot.awaiting_approval, nothing paid
def test_walk_away_line_is_skipped_not_charged(env)   # all asks above ceiling -> summary.skipped has the line, no deal
def test_out_of_credits_stops_cleanly(env)            # 0 credits -> autopilot.stopped reason out_of_credits, no payment
def test_groceries_only_skips_sourcing(env)           # no local lines -> straight to fill/approval
def test_real_payment_mode_never_autopays(env)        # payment_mode real + trusted -> awaiting_approval
def test_resume_stuck_marks_restart(env)              # started with no end event -> stopped(reason='restart')
```
- [ ] **Step 2:** Run it. Expected: it fails because `marketplace.autopilot` doesn't exist yet.
- [ ] **Step 3:** Implement it.
- [ ] **Step 4:** Run `checks/test_autopilot.py checks/test_i_task_flow.py`. Expected: pass.
- [ ] **Step 5:** Commit.

### Task A3: Approve resumes the run

**Files:** Modify: `marketplace/tasks.py` (`decide`), `marketplace/autopilot.py`; Test: `checks/test_autopilot.py`

**Interfaces:**
- When an `autopilot.awaiting_approval` task gets approved, `Autopilot.after_approval(task_id) -> dict` runs `execute` and then `autopilot.done`.
- `POST /approval/approve` calls it for autopilot tasks; the response is the final view.
- If the approval expired, it calls `request_approval` again and emits `autopilot.awaiting_approval`, which shows one new card.

- [ ] **Step 1: Tests.**
  - `test_approve_pays_and_finishes`: after approval, the run ends with `autopilot.done` and the summary.
  - `test_expired_approval_asks_again`: the clock moves past expiry, approve is called, and a new request appears with no crash.
- [ ] **Step 2:** Implement it, then run the tests. Expected: pass.
- [ ] **Step 3:** Commit.

### Task A4: Frontend autopilot view

**Files:** Modify: `frontend/src/workspace/Workspace.tsx`, `TaskList.tsx`, `ApproveScreen.tsx`, `Negotiation.tsx`, `Timeline.tsx`, `types.ts`, `api.ts`, `fixtures.ts`

**Interfaces:**
- Consumes the view's `summary` and the `autopilot.*` timeline events (`label` per kind added in `tasks.py` timeline labels);
- consumes `GET …/a2a`.

**Screens:**
- **Running:** a progress list with one row per step, e.g. "Finding sellers for the cake", "Negotiating with Sugar Rush Bakery", "Filling Zepto cart", "Paying". It polls the existing timeline every 2 seconds.
- **Awaiting approval:** a single card, "Approve ₹X for: …", with one Approve button and one Reject button.
- **Done:** "Done. Here's what I bought", with item, merchant and price rows, skipped rows with their reason, the total, and "Charged by Stripe (sandbox)".
- **Transcript:** read-only "Agent conversation" on each line, rendered from the A2A messages and showing the agent cards' names. The per-step buttons (Negotiate one round, Accept, Fill cart, Request approval, Pay) are hidden when the task is an autopilot task.

- [ ] **Step 1:** Implement it with mock fixtures for the three states. Run `npm --prefix frontend run build`. Expected: the build succeeds.
- [ ] **Step 2:** Commit.

### Task A5: Demo defaults and end-to-end check

**Files:** Modify: the onboarding guardrail defaults (`marketplace/onboarding.py` defaults), `.claude/launch.json` (add `SCOUT_AUTOPILOT=1`); Test: `checks/test_onboarding_product_wiring.py`

- [ ] **Step 1: Test.** New buyers default to `approval_mode = 'trusted_within_limits'` and `auto_approve_under_paise = 200000` (₹2,000). Real-payment tasks still require a human.
- [ ] **Step 2:** Implement it. Run the onboarding tests, then a 10-run simulation.
- [ ] **Step 3:** Run the full suite once, alone: `.venv/bin/python -m pytest -q -p no:cacheprovider checks/`. Expected: everything passes, apart from known live-only skips.
- [ ] **Step 4:** Browser check. The user types "Birthday party for 6 on Saturday: eggless chocolate cake, chips and cold drinks". Expected:
  - no clicks happen until the Done report, or one approval when the total is over ₹2,000;
  - the Stripe sandbox shows the INR charge;
  - the ledger shows the pending seller payout.
- [ ] **Step 5:** Commit. Ask the user before pushing.

---

## Order and parallelism

- Part 1 tasks F1–F5 are independent of each other. They can run in parallel worktrees, except that F4 and F5 both touch `tasks.py` and `api.ts`, so run those two one after the other.
- A1 is independent.
- A2 depends on F3 (buyer accept) and F4 (structured errors).
- A3 depends on A2.
- A4 depends on A1–A3.
- A5 runs last.
- Final whole-branch review: a 50-run simulation, then `superpowers:finishing-a-development-branch`.
