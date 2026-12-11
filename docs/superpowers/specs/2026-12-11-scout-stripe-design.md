# Scout for the Stripe hackathon — design

*2026-12-11. Submission deadline: Sunday 2026-12-13. Agreed in conversation with Parth. This replaces the Hedera/USDC design for this event.*

## Intent

Scout is a platform of personalised AI agents for consumers and businesses. Consumer agents find products, negotiate with business agents and close deals on their own, and keep watching for price drops and restocks. Businesses plug in sales agents that pitch and negotiate around the clock. Every agent action is a metered micro-transaction billed through Stripe.

It's built for a Stripe hackathon (Billing, usage-based pricing, micro-transactions), so judges must see Stripe doing the work: the agent's wallet, seller payouts, the platform fee and usage billing. The two things that make it credible are **agents that are safe with money** and **a clean, proper platform**.

## Goals (must be in the demo)

1. **Every agent is a Grok LLM.** This covers planning any request (not just parties), matching items, the buyer agent negotiating, the seller agent negotiating, and learning taste. Model-led steps are visible on the timeline.
2. **Three real shopping tiers with real carts:**
   - Quick commerce: Zepto and Instamart, through the user's own accounts.
   - E-commerce: Shopify stores through the Universal Commerce Protocol (`/api/ucp/mcp`).
   - Local businesses: Scout's own sellers, with agent-to-agent negotiation.
3. **The Stripe sandbox is the agent's wallet for everything** (decision **A**):
   - For each approved purchase, Stripe charges the user's saved card directly, for exactly the approved amount, after the guardrails are re-checked. There are no holds. A failure after payment is refunded.
   - Zepto, Instamart and Shopify are paid through **sandbox stand-in Connect accounts**, one per store, so the money flow is visible in Stripe. The real stores receive nothing in the sandbox. In real mode, quick commerce would be paid through UPI Reserve Pay.
   - Scout's sellers are Stripe Connect test accounts. Deals are charged directly to the seller's account with Scout's application fee, and a dispute refunds with the transfer reversed.
   - Stripe Billing meters agent actions: consumer searches, negotiations and alerts, and business outreach per consumer reached. Consumers buy credit packs or a subscription, and invoices come from Billing.
   - Nothing real is ordered on Zepto, Instamart or Shopify. Carts are real, and checkout stops before the store's own payment.
4. **Connect once.** On sign-up, the user creates an account, links Zepto and Instamart, saves a payment method and sets guardrails a single time. Tasks never ask again unless a token expires, and then they ask only for that one connection.
5. **Guardrails the agent can't touch:**
   - Spending limits: monthly, per-order and per-merchant caps.
   - Approval rules: an auto-approve threshold and always ask for new merchants.
   - Limits on the agent itself: negotiation rounds and outreach per day.
   - Rules are enforced in code at approval and again right before any charge. The model never sees budgets, caps or seller floors.
6. **Taste that's personal:** per-category preferences with a reason shown for each pick. Preferences are learned from accept/reject decisions and saved only when the user confirms.
7. **Watchers:** a consumer can ask the agent to watch an item for a price drop or restock. Each check costs credits, and a hit raises a task that needs approval.

## Non-goals

- Real orders on Zepto, Instamart or Shopify. Carts are real, and the stores' own checkout is never completed.

## Final phase (added 2026-12-11)

- Everything runs in the hackathon's single Stripe sandbox. There is no live mode.
- **One real Zepto order**, last: paid with the user's own UPI (Reserve Pay, then payment link, then cash on delivery), at most ₹300, behind the existing real-order gate. Stripe charges only Scout's fee.
- **Agent wallet top-ups:** the user adds money through Stripe Checkout, and the agent can only charge up to that balance.
- **Auth** is deferred to the end. It's optional, if time allows.
- Amazon, Flipkart, Myntra or AJIO. None of them offers an agent cart API, so at most they get a link out, and that's optional.
- Anything on-chain (Hedera, USDC, x402, ERC-8004, HCS).
- Metronome as a separate system. Stripe Billing Meters does the metering, and the pitch can mention Metronome as Stripe's high-volume path. *Builder's call: Metronome needs its own account, which we can't get by Sunday.*

## Anti-goals (a failure even if it "works")

- An agent that can spend beyond what the user approved, or charges anything other than the exact approved amount.
- A model output that moves money or changes a cart without code checking it first.
- Asking the user to reconnect or re-enter details for every task.
- Fake evidence: a simulated payment shown as a real order, or a model fallback hidden from the user.

## Constraints

- Python 3.12 backend (FastAPI, Supabase Postgres) and the React/Vite frontend already in `Scout/`. Build on them.
- Grok through xAI's OpenAI-compatible API (`XAI_API_KEY`), with structured output checked against Pydantic. The existing Ollama adapter stays as a fallback.
- One Stripe sandbox from the hackathon, with no Issuing. Setup scripts are safe to re-run, and nothing is deleted.
- Credentials stay in `.env`. The model never sees private limits.
- Two and a half days, built by parallel agents in separate worktrees with clear file ownership.

## Approaches considered

| Choice | Options | Picked |
|---|---|---|
| Real-money boundary | **A.** Stripe sandbox for everything · **B.** Stripe for Scout sellers plus real UPI Reserve Pay for Zepto/Instamart | **A** (Parth): the clearest Stripe story; B needs the deferred Zepto payment work and gives Stripe less to do |
| E-commerce | Shopify UCP · AJIO via Fynd · scraping Amazon/Flipkart | **Shopify UCP**: an open agent protocol on real stores. AJIO isn't exposed, and scraping breaks terms of service |
| LLM | Grok · Claude · Ollama | **Grok** (Parth) |
| Metering | Stripe Billing Meters · Metronome API | **Billing Meters** (builder's call, see Non-goals) |
| Accounts | Supabase Auth magic link · demo email login | **Supabase Auth**, with a fallback in the plan if it blocks |

## How it fits together

```
Consumer ─┐                                       ┌─ Zepto MCP (user OAuth) ── real cart
          ├─ Scout API ─ Grok agents ─ Providers ─┼─ Instamart MCP (user OAuth) ── real cart
Business ─┘     │                                 ├─ Shopify UCP (/api/ucp/mcp) ── real cart
                │                                 └─ Scout sellers ── seller agent (Grok) negotiates
                ├─ Guardrails + approval gate (code, not model)
                └─ Stripe sandbox: direct charge per purchase → payee Connect account (seller or store stand-in) + fee
                                   · Billing Meters + credits/subscription · webhooks → timeline
```

Existing pieces to reuse:
- the `Settlement` protocol (`hold` / `release` / `refund`; with Stripe, `hold` charges immediately)
- the approval gate (`approvals.py`: content-hash-bound, single-use)
- the task service and timeline (`tasks.py`)
- the onboarding service
- the Zepto and Instamart providers and the encrypted connection store
- the adversarial simulation (`scripts/sim`)

## Left to the builder

File layout, the module split, the Grok model variant, exact meter names and prices, and UI details within the existing workspace design.
