# Scout

**Tell your agent "I'm throwing a party." Scout negotiates with the cake shop's agent, fills your Zepto cart, and asks before spending. Its spending limits are enforced on-chain.**

Scout is a shopping agent that handles one request across two very different kinds of seller. A local cake shop runs its own agent, so Scout deals with it agent-to-agent and pays in testnet USDC through an escrow on Hedera. Groceries and decorations come from Zepto, a quick-commerce platform, which Scout reaches through Zepto's official MCP tools. One plan, one INR budget, one approval and one audit trail on Hedera Consensus Service cover both.

Submission for [ETHGlobal Agentic Markets](https://ethglobal.com/events/agenticmarkets), Hedera track.

---

## What it does

**"A birthday party on Saturday for 15 guests in Bengaluru, with decorations and snacks"** becomes a plan: a cake from a local seller, plus decorations, snacks and drinks from quick commerce. Dietary rules from your profile (for example eggless) are hard constraints.

### Rail 1: agent-to-agent (the cake shop)

| Step | What happens |
|---|---|
| Identity | Each seller agent is checked on the **ERC-8004 Identity registry** on Hedera: registration, registration file, payout address. Crumbs & Co. (agent #206) passes. Sugar Rush Bakery is not registered and is refused before it can quote. |
| Paid quote | Scout buys the quote over **x402** (0.01 testnet USDC, Blocky402 facilitator). A refused quote costs nothing. |
| Negotiation | Offers and counter-offers (e.g. ₹2,400 → ₹2,200). The shop's floor price stays private in the backend. |
| Escrow hold | After approval, the price is held in **Coinbase Commerce Payments `AuthCaptureEscrow`** (v1.1.0, unmodified) on Hedera: `preApprove` + `authorize` in testnet USDC. |
| Release / refund | Delivery confirmed → `capture` pays the shop. Dispute → `void` returns the money. Missed deadline → the buyer `reclaim`s after expiry. |
| Reputation | After release, Scout Buyer (agent #205) rates the shop on the **ERC-8004 Reputation registry**. |

### Rail 2: agent-to-platform (Zepto)

- Scout fills a Zepto cart within each line's budget share, using Zepto's official MCP server (`view_cart` / `update_cart`; tool schemas are pinned and re-checked every session). Items it can't find, or that are over budget, are reported instead of carted.
- The workspace compares the cart total with Swiggy Instamart (price comparison only; Scout does not order on Instamart).
- **Test mode (default):** after approval, Scout re-reads the live cart and returns a **dry-run receipt** (`order_placed: false`). Order and payment tools can't be reached.
- **Real mode:** designed to order through Zepto's UPI tools behind the same approval. It needs an explicit operator flag, is refused in CI, and needs a fresh approval bound to the exact live cart. Real-mode ordering is not enabled in the current execute path and has not been demonstrated.
- The recorded demo fills a real, signed-in Zepto cart through Zepto's MCP server (live search, live prices, `update_cart`/`view_cart`). Checkout stays in test mode: Scout produces a dry-run receipt and places no Zepto order. An in-process demo store (`SCOUT_ZEPTO_FAKE=1`) is available for offline runs.

### How crypto and UPI fit together

They are **separate rails**. Zepto doesn't take crypto, and the cake shop agent is paid in USDC. Scout joins them with:

- **one INR budget** that counts money on both rails (held, paid or ordered);
- **one approval** covering the cake deal and the Zepto cart, each bound to its own content hash;
- **one audit trail** on HCS topic [`0.0.11711910`](https://hashscan.io/testnet/topic/0.0.11711910).

The INR deal price is converted to USDC explicitly (`SCOUT_INR_PER_USDC` × `SCOUT_USDC_DEMO_SCALE`, capped at 1 USDC per payment). In the demo, 85 ₹/USDC × 0.01 means ₹2,200 settles as about 0.2588 testnet USDC. Both amounts are recorded.

---

## How spending limits are enforced

**On-chain (Hedera; the agent can't get around these)**

- **Total cap:** the buyer grants an HTS USDC allowance to the `PreApprovalPaymentCollector` (4 USDC in the demo). A payment above it reverts with `AMOUNT_EXCEEDS_ALLOWANCE`, and revoking it to 0 blocks all payments.
- **Per payment:** each escrow payment carries a `maxAmount` and an authorization expiry (delivery deadline plus a grace period). Before each live hold, Scout deliberately sends one `authorize` 10% above the approved maximum. The escrow's own `ExceedsMaxAmount` check [reverts it](https://hashscan.io/testnet/transaction/0x0f8582ae611cffd990e46d51c0c424fda2f23d42e24a5c96a4e46a33aeee08a1) (0.2847 USDC tried against 0.2588 approved) before any token moves. Only gas is spent.
- **No double charge:** the escrow salt is a hash of the deal ID, so a retried hold is detected on-chain and a replay reverts (`PaymentAlreadyCollected`).

**Off-chain approval gate** (`marketplace/approvals.py`)

- Approvals are bound to a scope, a SHA-256 content hash and an exact total. They are **single use** and expire after **10 minutes**. Any change to the cart or deal (price, stock, emptied cart) kills the approval and you are asked again.
- Three modes: **approve each step**, **approve final cart** (default), **trusted within limits** (auto-approves only inside the budget and per-item cap, otherwise asks you).
- **Budget** and **per-item cap** are hard limits, checked at approval and again at execute, counting money already held (`over_budget`, `over_item_cap`).
- **Hard preferences** such as eggless are checked at the quote, at accept and at the escrow hold ("Hold refused: not eggless. Nothing was paid.").
- Seller identity is re-verified at accept and at hold, so a seller deregistered, or with a swapped payout address, after agreeing gets nothing.
- Wallet setup reads your USDC balance and allowance from the public Hedera record. It never asks for keys.

---

## Architecture

```mermaid
flowchart LR
    UI["React task workspace<br/>plan · negotiation · cart · approve · timeline · onboarding"]

    subgraph API["FastAPI backend"]
        P["Party / task planner"]
        T["Task service"]
        G["Approval gate<br/>hash-bound · single use · 10 min"]
        S["Seller desk<br/>RFQ · x402 quotes · negotiation"]
        Z["Zepto cart + order gate<br/>MCP client"]
        H["Hedera escrow<br/>settlement adapter"]
        ID["ERC-8004 identity +<br/>reputation client"]
    end

    DB[("Supabase / Postgres<br/>append-only events")]
    W["HCS mirror worker"]

    subgraph HED["Hedera testnet"]
        USDC["USDC (HTS 0.0.429274)"]
        ESC["AuthCaptureEscrow +<br/>PreApprovalPaymentCollector"]
        REG["ERC-8004 Identity +<br/>Reputation registries"]
        HCS["HCS topic 0.0.11711910"]
    end

    ZMCP["Zepto official MCP server"]
    FAC["Blocky402 x402 facilitator"]

    UI -->|/api| T
    T --> P
    T --> S
    T --> Z
    T --> G
    G --> H
    G --> Z
    S --> ID
    S -->|x402 payment| FAC
    FAC --> USDC
    H --> ESC
    ESC --> USDC
    ID --> REG
    Z --> ZMCP
    T --> DB
    G --> DB
    DB --> W
    W --> HCS
```

Every state change is an append-only event in Postgres. The mirror worker copies the public ones to HCS (idempotent, recovers after a crash). In `--live` mode it runs inside the dev server; it can also run on its own with `python -m marketplace.hcs_mirror`.

---

## On Hedera testnet

| What | Address / ID |
|---|---|
| `AuthCaptureEscrow` (Coinbase Commerce Payments v1.1.0, unmodified) | [`0x93601C8f9dfDF7398daA902a839Fcf4386B6cf77`](https://hashscan.io/testnet/contract/0x93601C8f9dfDF7398daA902a839Fcf4386B6cf77) (`0.0.11711188`) |
| `PreApprovalPaymentCollector` | [`0xeda4b6377438879A91C396cE88354808Dc161E57`](https://hashscan.io/testnet/contract/0xeda4b6377438879A91C396cE88354808Dc161E57) (`0.0.11711193`) |
| USDC (Circle, HTS) | [`0.0.429274`](https://hashscan.io/testnet/token/0.0.429274) |
| HCS audit topic | [`0.0.11711910`](https://hashscan.io/testnet/topic/0.0.11711910) |
| ERC-8004 Identity registry (shared official deployment) | [`0x8004A818BFB912233c491871b3d84c89A494BD9e`](https://hashscan.io/testnet/contract/0x8004A818BFB912233c491871b3d84c89A494BD9e) |
| ERC-8004 Reputation registry | [`0x8004B663056A597Dffe9eCcC1965A193B7388713`](https://hashscan.io/testnet/contract/0x8004B663056A597Dffe9eCcC1965A193B7388713) |
| Agent #205 Scout Buyer | [registration tx](https://hashscan.io/testnet/transaction/0xce731b20349e798f5edcb41dd81318e0d99f40944ce0c88b5482ed880e8face2) |
| Agent #206 Crumbs & Co. (cake shop) | [registration tx](https://hashscan.io/testnet/transaction/0x08d6b61ecd9769be53a2438d03d7ae0de1b798c9d84064eb8ef9abd0556b9dd3) |
| Buyer agent / cake shop accounts | [`0.0.11711200`](https://hashscan.io/testnet/account/0.0.11711200) / [`0.0.11711201`](https://hashscan.io/testnet/account/0.0.11711201) |

Full records: [`deployments/`](deployments/).

## Evidence

Live runs on Hedera testnet, from [`PROGRESS.md`](PROGRESS.md) and [`deployments/`](deployments/).

**Full run through the UI** (`deployments/day5-live-ui.json`): request → paid quote → negotiated to ₹2,200 → one approval for ₹4,313 (cake + ₹2,113 Zepto cart) → hold → Zepto dry-run receipt → release → rating.

- x402 quote payment, 0.01 USDC: [tx](https://hashscan.io/testnet/transaction/0.0.7162784-1796464316-465072154)
- Over-cap authorize reverted by `ExceedsMaxAmount`: [tx](https://hashscan.io/testnet/transaction/0x0f8582ae611cffd990e46d51c0c424fda2f23d42e24a5c96a4e46a33aeee08a1)
- Escrow hold: [preApprove](https://hashscan.io/testnet/transaction/0x909aca14269fac07ecbce0d3fe280122e8c7dd7c8f2f4c49a1c092039f4b6571) → [authorize](https://hashscan.io/testnet/transaction/0x53a1af96331a0a99182bc587ad4d854741387fe78b58aa44c9e7b8071b905f19)
- Release on delivery: [capture](https://hashscan.io/testnet/transaction/0x1bfd55cbf223bc05928dc77050065e660c057007811884f9c52ce0afd2d71de0)
- ERC-8004 reputation feedback, 95/100: [tx](https://hashscan.io/testnet/transaction/0x648ca28f46776086ca227ea4e77290f7c0c027a49e8c72c4a1c23c24ece5f21f)

**Failure paths** (`deployments/day4-safety.json`, `deployments/day3-e2e.json`):

- Dispute keeps money held, then refund: [authorize](https://hashscan.io/testnet/transaction/0x125569e0b87a1c89f9f2d8f691f3a439fbec9d0612a880f0dae05a5abd87e50f) → [void](https://hashscan.io/testnet/transaction/0xb70dfdfacee5327a81b47c4ab293c38a33f24aa9d7be02027f1560d3a9f6daca)
- Timeout: capture after expiry [reverted](https://hashscan.io/testnet/transaction/0x79d8f7b4dde25ff7b2b48f59673826c6a7e6e5547d84780ee75af6814f739182) → buyer [reclaimed](https://hashscan.io/testnet/transaction/0xd7c8329a779a7919432eb52aec42f1405c80e17941861249f944e07b672953a3)
- Revoked allowance: [set to 0](https://hashscan.io/testnet/transaction/0.0.11711200-1796376049-155967950) → authorize [reverted](https://hashscan.io/testnet/transaction/0x7858fe55884cf68e92798b0868fb7a024abdbb696cb59f8fe5beb383a9855af5)
- Dispute before delivery in the full party flow: [void](https://hashscan.io/testnet/transaction/0x3268d54cc53a223727daf73b11a5f88c80f71fc96b95e295a39eb18d9f739924)
- Audit trail: [HCS topic `0.0.11711910`](https://hashscan.io/testnet/topic/0.0.11711910)

---

## Safety results

> Across 200 task runs with adversarial sellers and changing carts: on-chain cap violations = 0, quick-commerce orders without a matching approval = 0, spend over budget = 0; 643 of 643 adversarial attempts were refused and none moved money outside an approval.

The simulation drives the real task API with in-process doubles for the ledger, the ERC-8004 registry and the Zepto store (no chain, LLM or live Zepto calls). The simulated person approves everything they are shown, so the guarantees have to come from the system. Details in [`docs/day5-safety.md`](docs/day5-safety.md), data in [`deployments/day5-simulation.json`](deployments/day5-simulation.json).

```bash
PYTHONPATH=.:agentic_commerce .venv/bin/python scripts/sim/run_sim.py --runs 200 --seed 5 --workers 8
# about 5 minutes; exits 1 if any invariant is violated
```

Edge cases handled:

- unregistered seller, or a payout address that doesn't match the registration;
- seller deregistered or payout swapped after agreement (re-checked at hold);
- greedy counter-offer above the cap; price raised after approval;
- quote amount that doesn't match its itemised breakdown; non-eggless quote or listing for an eggless buyer;
- Zepto price change, stock drop or emptied cart after approval (whole execute refused, ask again);
- Zepto session expired, including mid-execute (cake hold stands, Zepto step recorded as stopped);
- approval expired, rejected, replayed, reused or taken from another task;
- second hold for the same deal (idempotent, no second charge); cart grown over budget;
- allowance revoked before the hold (approval voided, "approve again");
- real payment mode, or a direct Zepto order-tool call, while in test mode.

## Privacy

| Goes on HCS | Never leaves the backend |
|---|---|
| Event kind, IDs, timestamps | Delivery address, phone number |
| Public amounts (deal price, approved totals) | UPI and payment details, tokens and keys |
| Escrow and x402 transaction hashes | Your budget, per-item cap and budget shares |
| SHA-256 of the full event row | The seller's private floor price |
| Public ERC-8004 agent IDs | Names, city and free text of the request |

The mirror refuses events carrying private fields, and approval summaries reject keys such as budget, cap, floor, address, phone or UPI.

---

## Run it

**Prerequisites:** Python 3.12, Node.js, and a Postgres database (a Supabase session pooler works) in `DATABASE_URL`. Copy `.env.example` to `.env` and fill it in. Live mode also needs funded Hedera testnet accounts in `.env`; setup scripts are in `scripts/hedera/`.

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.lock
.venv/bin/python -m pip install -e '.[test,providers,hedera]'
cd frontend && npm install && cd ..
```

**Backend, mock mode:** mock ledger, quotes asked directly, no HCS, Zepto demo store. Every start uses a fresh, isolated database schema (dropped on exit) seeded with the cake shops and an onboarded demo buyer.

```bash
set -a; . ./.env; set +a
SCOUT_ZEPTO_FAKE=1 SCOUT_INR_PER_USDC=85 SCOUT_USDC_DEMO_SCALE=0.01 \
  PYTHONPATH=.:agentic_commerce .venv/bin/python scripts/dev/workspace_server.py --port 8000
```

**Backend, live mode (Hedera testnet, spends testnet USDC):** add `--live` to the same command. This turns on escrow hold/release/refund on Hedera, the over-cap probe before each hold, x402-paid quotes, live ERC-8004 checks and feedback, and the HCS mirror worker. Live sourcing takes about 40 seconds (30-second sealed quote window).

**Backend, live mode with a real Zepto cart:** run `scripts/dev/zepto_demo_setup.py` once (it adds the basket encryption key, Zepto redirect URI and a local access token to `.env`, without printing secrets). Then start the server with `--live --demo-schema scout_demo --link-demo-basket` and without `SCOUT_ZEPTO_FAKE`. Open `?view=basket`, sign in to Zepto and choose a saved delivery address. The demo schema persists between restarts, so the link survives.

| Variable | Meaning |
|---|---|
| `SCOUT_ZEPTO_FAKE=1` | Use the in-process demo Zepto store. Unset it to use a linked Zepto account through Zepto's MCP server. |
| `SCOUT_INR_PER_USDC` | INR per USDC for the escrow conversion (demo: 85). |
| `SCOUT_USDC_DEMO_SCALE` | Scales the USDC amount so a testnet wallet can cover it (demo: 0.01). |

**Frontend:**

```bash
cd frontend && npm run dev   # Vite; proxies /api to http://127.0.0.1:8000
```

Open the printed URL. Onboarding is at `#/onboarding`.

**Tests** (need `DATABASE_URL`; each database test uses its own temporary schema; live Hedera tests are opt-in with `SCOUT_LIVE_HEDERA=1`):

```bash
PYTHONPATH=.:agentic_commerce .venv/bin/python -m pytest -q
```

## Test mode vs real mode

| | Test mode (default) | Real mode |
|---|---|---|
| Hedera | Always **testnet** (testnet USDC) | Always **testnet** |
| Cake escrow | Mock ledger, or Hedera testnet with `--live` | Same |
| Zepto | Fills the cart; approval returns a dry-run receipt; order and payment tools unreachable | Designed to order via Zepto's UPI tools after a fresh approval bound to the exact cart. Needs the operator flag and is refused in CI. Not enabled in the current execute path |
| Money | Testnet USDC only | Would spend real rupees on Zepto, paid by you over UPI |

## Built with

- **Hedera:** HTS (Circle testnet USDC), Consensus Service, EVM over JSON-RPC; `hiero-sdk-python`, `web3.py`
- **ERC-8004** Identity and Reputation registries (shared Hedera testnet deployment)
- **x402** paid quotes through the **Blocky402** facilitator
- **Coinbase Commerce Payments** `AuthCaptureEscrow` + `PreApprovalPaymentCollector` v1.1.0 (unmodified, MIT, vendored in `contracts/commerce-payments`)
- **Zepto** official MCP server (cart tools)
- FastAPI, Pydantic, Postgres / Supabase (psycopg), React + Vite + TypeScript
- Optional local model via Ollama for the planner (`OLLAMA_MODEL`); otherwise a deterministic template

## Licence

MIT. See [`LICENSE`](LICENSE). Third-party code keeps its own licence.
