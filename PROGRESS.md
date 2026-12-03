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

### Next (Day 2)
`HederaEscrowSettlement` behind `Settlement`; HCS audit topic and mirror worker; x402-gated quote endpoint paid by the buyer agent; Crumbs & Co. cake shop agent wired into negotiation.
