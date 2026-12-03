# Global basket validation — 2026-10-14

Executed locally with Python 3.12.14 in `.venv-integration` on
`codex/semantic-discovery-clm`. These results describe the working tree, not a
committed release. No real database, provider account, payment or model download
was used.

## Executed checks

- `python -m pytest -q checks/test_basket.py checks/test_zepto_contract.py checks/test_semantic_contract.py agentic_commerce/tests --ignore=agentic_commerce/tests/test_neo4j.py`: **125 passed**.
- `npm run build` in `frontend`: TypeScript and Vite production build passed.
- `python agentic_commerce/build_notebook.py`: regenerated notebook and 93 checksums.
- `python verify_notebook_smoke.py`: notebook JSON/checksums/extracted source verification passed, 12 code cells executed; three basket lines matched with zero model calls. Its embedded standalone suite reported **83 passed, 2 skipped** (live Neo4j). Dependency installation was intercepted; already-installed dependencies were used.
- Browser test against the explicitly synthetic memory API on port 8011 and frontend on port 5174: authenticated with public demo token, added milk quantity 2, bread quantity 1 and refurbished iPhone quantity 1; all three matched. Groceries stopped at quick commerce; the phone reached P2P. Selected all offers; grocery group totaled ₹125 (₹105 items + one ₹20 fee), separate P2P group totaled ₹45,000. Both refreshed handoffs saved selected details, no fabricated URL, and order status unknown.
- Mocked OAuth tests cover PKCE, owner/browser binding, one-use state, encryption, issuer validation, disconnect/revocation, schema drift, reviewed status, access-log redaction and connection commit conflicts. No real authenticated MCP tools were inspected or executed.

These counts overlap: the notebook standalone suite is also covered by the
125-test command, so the counts must not be added together.

## Deferred and incomplete scope

- PostgreSQL aggregate persistence/restart/concurrency, schema application and exact-selection P2P transaction integration need isolated temporary-schema runs. Existing database-backed suites were not run.
- Real Zepto login, accepted callback registration, authenticated schemas, location semantics, stock/fee evidence and live handoff links are unverified. Search remains gated by a reviewed schema contract.
- Default basket matching is lexical. Injected semantic matching is unit-tested with doubles; actual encoder/reranker and Kaggle GPU/model quality/latency/memory are unverified.
- Basket P2P owner-history/diversity ranking and quote-required affordability, model query reformulation, ecommerce providers, and the frontend P2P transaction-authorization form remain implementation work. Existing legacy ranking/transaction routes remain available.
- Static bearer-token ownership is a local prototype authentication boundary, not production SSO. No real orders or payments are represented by demo handoffs.

See [the setup and boundary guide](../docs/global-basket.md) for configuration,
API routes and the original roadmap.
