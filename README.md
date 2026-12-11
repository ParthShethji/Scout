# Scout

**Tell your agent "I'm throwing a party." Scout negotiates with the cake shop's agent, fills your Zepto cart, and asks before spending.**

Scout is a shopping agent that handles one request across two very different kinds of seller. A local cake shop runs its own agent, so Scout deals with it agent-to-agent. Groceries and decorations come from Zepto, a quick-commerce platform, which Scout reaches through Zepto's official MCP tools. One plan, one INR budget, one approval and one audit trail (append-only events in Postgres) cover both.

Settlement currently runs on a mock ledger. A Stripe adapter is being added.

---

## What it does

**"A birthday party on Saturday for 15 guests in Bengaluru, with decorations and snacks"** becomes a plan: a cake from a local seller, plus decorations, snacks and drinks from quick commerce. Dietary rules from your profile (for example eggless) are hard constraints.

### Rail 1: agent-to-agent (the cake shop)

| Step | What happens |
|---|---|
| Verification | Each seller agent is checked against the marketplace registry (the `agents` table; `status='active'` counts as verified). A seller that is not active is refused before it can quote, and checked again at accept and at hold. |
| Quote | Scout asks the seller agent for a quote from its menu. A refused quote creates no offer. |
| Negotiation | Offers and counter-offers (e.g. ₹2,400 → ₹2,200). The shop's floor price stays private in the backend. |
| Hold | After approval, the price is held on the settlement ledger (the mock ledger today). |
| Release / refund | Delivery confirmed releases the money to the shop. A dispute keeps it held; a refund returns it. |

### Rail 2: agent-to-platform (Zepto)

- Scout fills a Zepto cart within each line's budget share, using Zepto's official MCP server (`view_cart` / `update_cart`; tool schemas are pinned and re-checked every session). Items it can't find, or that are over budget, are reported instead of carted.
- The workspace compares the cart total with Swiggy Instamart (price comparison only; Scout does not order on Instamart).
- **Test mode (default):** after approval, Scout re-reads the live cart and returns a **dry-run receipt** (`order_placed: false`). Order and payment tools can't be reached.
- **Real mode:** designed to order through Zepto's UPI tools behind the same approval. It needs an explicit operator flag, is refused in CI, and needs a fresh approval bound to the exact live cart. Real-mode ordering is not enabled in the current execute path and has not been demonstrated.
- The recorded demo fills a real, signed-in Zepto cart through Zepto's MCP server (live search, live prices, `update_cart`/`view_cart`). Checkout stays in test mode: Scout produces a dry-run receipt and places no Zepto order. An in-process demo store (`SCOUT_ZEPTO_FAKE=1`) is available for offline runs.

### One plan across both rails

- **one INR budget** that counts money on both rails (held, paid or ordered);
- **one approval** covering the cake deal and the Zepto cart, each bound to its own content hash;
- **one audit trail** of append-only events.

---

## How spending limits are enforced

**Approval gate** (`marketplace/approvals.py`)

- Approvals are bound to a scope, a SHA-256 content hash and an exact total. They are **single use** and expire after **10 minutes**. Any change to the cart or deal (price, stock, emptied cart) kills the approval and you are asked again.
- Three modes: **approve each step**, **approve final cart** (default), **trusted within limits** (auto-approves only inside the budget and per-item cap, otherwise asks you).
- **Budget** and **per-item cap** are hard limits, checked at approval and again at execute, counting money already held (`over_budget`, `over_item_cap`).
- **Hard preferences** such as eggless are checked at the quote, at accept and at the hold ("Hold refused: not eggless. Nothing was paid.").
- Seller status is re-verified against the registry at accept and at hold, so a seller suspended after agreeing gets nothing.

---

## Architecture

```mermaid
flowchart LR
    UI["React task workspace<br/>plan · negotiation · cart · approve · timeline · onboarding"]

    subgraph API["FastAPI backend"]
        P["Party / task planner"]
        T["Task service"]
        G["Approval gate<br/>hash-bound · single use · 10 min"]
        S["Seller desk<br/>RFQ · quotes · negotiation"]
        Z["Zepto cart + order gate<br/>MCP client"]
        L["Settlement<br/>mock ledger"]
    end

    DB[("Supabase / Postgres<br/>agents registry · append-only events")]
    ZMCP["Zepto official MCP server"]

    UI -->|/api| T
    T --> P
    T --> S
    T --> Z
    T --> G
    G --> L
    G --> Z
    S -->|verify seller| DB
    Z --> ZMCP
    T --> DB
    G --> DB
    L --> DB
```

Every state change is an append-only event in Postgres.

---

## Safety results

The simulation drives the real task API with in-process doubles for the ledger, the seller registry and the Zepto store (no LLM or live Zepto calls). The simulated person approves everything they are shown, so the guarantees have to come from the system.

```bash
PYTHONPATH=.:agentic_commerce .venv/bin/python scripts/sim/run_sim.py --runs 200 --seed 5 --workers 8
# exits 1 if any invariant is violated
```

Edge cases handled:

- unregistered seller; seller deregistered after agreement (re-checked at hold);
- greedy counter-offer above the cap; price raised after approval;
- quote amount that doesn't match its itemised breakdown; non-eggless quote or listing for an eggless buyer;
- Zepto price change, stock drop or emptied cart after approval (whole execute refused, ask again);
- Zepto session expired, including mid-execute (cake hold stands, Zepto step recorded as stopped);
- approval expired, rejected, replayed, reused or taken from another task;
- second hold for the same deal (idempotent, no second charge); cart grown over budget;
- real payment mode, or a direct Zepto order-tool call, while in test mode.

## Privacy

Never leaves the backend: delivery address, phone number, UPI and payment details, tokens and keys, your budget, per-item cap and budget shares, the seller's private floor price, and the names, city and free text of the request. Approval summaries reject keys such as budget, cap, floor, address, phone or UPI.

---

## Run it

**Prerequisites:** Python 3.12, Node.js, and a Postgres database (a Supabase session pooler works) in `DATABASE_URL`. Copy `.env.example` to `.env` and fill it in.

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.lock
.venv/bin/python -m pip install -e '.[test,providers]'
cd frontend && npm install && cd ..
```

**Backend:** mock ledger, Zepto demo store. Every start uses a fresh, isolated database schema (dropped on exit) seeded with the cake shops and an onboarded demo buyer.

```bash
set -a; . ./.env; set +a
SCOUT_ZEPTO_FAKE=1 PYTHONPATH=.:agentic_commerce .venv/bin/python scripts/dev/workspace_server.py --port 8000
```

**Backend with a real Zepto cart:** run `scripts/dev/zepto_demo_setup.py` once (it adds the basket encryption key, Zepto redirect URI and a local access token to `.env`, without printing secrets). Then start the server with `--demo-schema scout_demo --link-demo-basket` and without `SCOUT_ZEPTO_FAKE`. Open `?view=basket`, sign in to Zepto and choose a saved delivery address. The demo schema persists between restarts, so the link survives.

| Variable | Meaning |
|---|---|
| `SCOUT_ZEPTO_FAKE=1` | Use the in-process demo Zepto store. Unset it to use a linked Zepto account through Zepto's MCP server. |
| `SCOUT_SETTLEMENT` | `mock` (default). `stripe` is reserved for the Stripe adapter. |

**Frontend:**

```bash
cd frontend && npm run dev   # Vite; proxies /api to http://127.0.0.1:8000
```

Open the printed URL. Onboarding is at `#/onboarding`.

**Tests** (need `DATABASE_URL`; each database test uses its own temporary schema):

```bash
PYTHONPATH=.:agentic_commerce .venv/bin/python -m pytest -q
```

## Test mode vs real mode

| | Test mode (default) | Real mode |
|---|---|---|
| Cake settlement | Mock ledger | Mock ledger (Stripe adapter pending) |
| Zepto | Fills the cart; approval returns a dry-run receipt; order and payment tools unreachable | Designed to order via Zepto's UPI tools after a fresh approval bound to the exact cart. Needs the operator flag and is refused in CI. Not enabled in the current execute path |
| Money | No real money moves | Would spend real rupees on Zepto, paid by you over UPI |

## Built with

- **Zepto** official MCP server (cart tools)
- FastAPI, Pydantic, Postgres / Supabase (psycopg), React + Vite + TypeScript
- Optional local model via Ollama for the planner (`OLLAMA_MODEL`); otherwise a deterministic template

## Licence

MIT. See [`LICENSE`](LICENSE). Third-party code keeps its own licence.
