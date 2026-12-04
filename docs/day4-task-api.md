# Day 4 — task workspace contract

Shared by four parallel workstreams. Design: `docs/design/day4/*.dc.html` (open in a browser; also on the
canvas "Scout task workspace — layout plan"). Types and mock data: `frontend/src/workspace/{types,fixtures}.ts`.
**Do not change this file, `types.ts` or `fixtures.ts`.** If the contract is wrong, say so in your report;
additive, optional fields are fine and must be listed in the report.

## Concepts

- A **task** is any request a buyer gives Scout ("a birthday party", "weekly groceries"). Today the planner
  (`marketplace/party_planner.py`) produces it; `task_id` = the planner's `party_id`. Nothing in the API or UI
  says "party" except the task's own title.
- Lines are grouped by **source**: `local` (P2P sellers, negotiated, escrow), `quick_commerce` (Zepto now;
  Instamart later), `ecommerce` (always empty and `available: false` for now).
- Money is integer paise. USDC is integer units (6 decimals). Budget, caps and floors are owner-only: they appear
  in API responses to the owner, never in events or HCS.
- One approval covers every ready component of a task (`marketplace/approvals.py`, `party_checkout.py`).

## Routes (prefix `/api/tasks`, JSON; errors `{"detail": {"code": "...", "message": "..."}}`)

| Method | Path | Body | Returns |
|---|---|---|---|
| POST | `` | `{buyer_id, text}` | `TaskView` (201) |
| GET | `?buyer_id=` | | `TaskSummary[]` newest first |
| GET | `/{task_id}` | | `TaskView` |
| PATCH | `/{task_id}/settings` | `{approval_mode?, payment_mode?}` | `TaskView` |
| POST | `/{task_id}/lines/{line_id}/source` | | `TaskView` (local line: discovery → RFQ with paid quotes → quotes opened) |
| GET | `/{task_id}/lines/{line_id}/negotiation` | | `NegotiationView` |
| POST | `/{task_id}/lines/{line_id}/negotiate` | | `NegotiationView` (one round) |
| POST | `/{task_id}/lines/{line_id}/accept` | | `NegotiationView` (deal created) |
| POST | `/{task_id}/cart/fill` | `{provider?: "zepto"}` | `TaskView` |
| POST | `/{task_id}/cart/items` | `{product_variant_id, store_product_id, quantity}` (0 removes) | `TaskView` |
| POST | `/{task_id}/cart/lines/{line_id}/skip` | `{phrase}` | `TaskView` |
| POST | `/{task_id}/approval` | | `TaskView` (approval request over all ready components) |
| POST | `/{task_id}/approval/approve` | | `TaskView` |
| POST | `/{task_id}/approval/reject` | | `TaskView` |
| POST | `/{task_id}/execute` | | `TaskView` (escrow hold + Zepto receipt; 409 `approval_required` etc. without one) |
| POST | `/{task_id}/lines/{line_id}/confirm` | | `TaskView` (escrow release) |
| POST | `/{task_id}/lines/{line_id}/dispute` | | `TaskView` (money stays held) |
| GET | `/{task_id}/timeline` | | `TimelineView` |

Error codes the UI must handle: `approval_required`, `approval_mismatch`, `approval_expired`,
`approval_consumed`, `real_mode_not_enabled`, `real_mode_forbidden_in_ci`,
`real_mode_payment_method_not_chosen`, `zepto_session_expired`, `delivery_address_required`,
`not_found`, `invalid_state`.

## Zepto in the app

`SCOUT_ZEPTO_FAKE=1` serves Zepto from an in-process fake store (the same catalog as the test double), shown in
the UI as "Demo store". Without it, the task's buyer must have a basket link (onboarding step 3) and a connected
Zepto account. Order and payment tools stay unreachable in test mode.

## Shapes

See `frontend/src/workspace/types.ts` — it is the source of truth for field names. The backend returns exactly
those fields (snake_case as written there).

## Timeline

Every event of the task (plan, identity checks, quote payments, offers, refused attempts, approval, escrow
steps, Zepto receipt) in time order. `links` carry an HCS link once the mirror worker has posted the event
(`https://hashscan.io/testnet/transaction/<consensus_timestamp>`), and a HashScan tx link for on-chain steps.
`tone`: `ok` green, `refused` red, `held` amber, `pending` hollow.

## Screens (frontend, hash routes)

| Route | Screen | Owner |
|---|---|---|
| `#/` and `#/tasks/:id` | 1 · Task workspace (task list, source groups, checkout rail) | B |
| `#/tasks/:id/approve` | 4 · Approve & pay | B |
| `#/tasks/:id/lines/:line/negotiation` | 2 · Negotiation | C |
| `#/tasks/:id/cart` | 3 · Quick-commerce cart | C |
| `#/tasks/:id/timeline` | 5 · Timeline | C |

`?mock=1` makes `api.ts` answer from `fixtures.ts` so the UI works without a backend.
The old basket app stays reachable at `?view=basket`, the legacy app at `?view=legacy`.
