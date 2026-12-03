# Scout

**Tell your agent "I'm throwing a party." Scout negotiates with the cake shop's agent, fills your Zepto cart, and asks before spending. Its spending limits are enforced on-chain.**

Built for [ETHGlobal Agentic Markets](https://ethglobal.com/events/agenticmarkets) (Dec 3–10, 2026).

## What it does

One request covers two kinds of commerce:

- **Agent-to-agent:** Scout finds a local seller's agent, checks its ERC-8004 identity on Hedera, pays for a quote over x402 and negotiates. The payment is held in escrow in testnet USDC and released only when the order is delivered.
- **Agent-to-platform:** Scout searches Zepto and Swiggy Instamart, fills your Zepto cart and orders only after you approve.

Your budget and approval rules apply to both. Every step is logged to Hedera Consensus Service.

## Status

Hackathon work in progress. See [`PROGRESS.md`](PROGRESS.md) for daily status.

## Built with

Hedera (HTS USDC, Consensus Service, Agent Kit), ERC-8004 identity and reputation registries, x402 via the Blocky402 facilitator, Coinbase Commerce Payments `AuthCaptureEscrow` (unmodified, MIT), the official Zepto and Swiggy Instamart MCP servers, FastAPI, React.

## Safety

- Hedera runs on **testnet only**.
- Zepto orders run in **test mode** by default, which fills the cart and never orders. Real mode needs an explicit toggle and a fresh approval each run, and you complete UPI payment in your own app.
- The agent never holds signing keys or payment credentials.

## Licence

MIT. See [`LICENSE`](LICENSE). Third-party code keeps its own licence.
