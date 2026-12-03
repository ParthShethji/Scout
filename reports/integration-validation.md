# Integration validation — 2026-10-11

Branch: `codex/integrate-user-graph-network`.

Combined sources:
- `network-and-discovery`: `72a762bff7b6264cae5b0a8afa5dd87ab6a7f54b`
- `user-graph`: `0cda0e128333ce101a54f029c72eb9e192c93a17`

Final Python 3.12.14 test run: **100 passed, 2 skipped**, 368 seconds.
Command: `python -m pytest -q --tb=short --show-capture=no`.
The run includes both original test suites and 14 integration tests. Database
tests used unique temporary Supabase schemas, removed by the test fixtures.
The application schema was not reset. Credentials were loaded from the existing
local configuration and were not copied into the integration checkout or Git.

Verified integration behavior:
- Graph intent and personal relevance over authoritative marketplace inventory.
- Separate marketplace, match-confidence, and combined ordering scores.
- Explicit category/identity/attribute mappings and decimal currency conversion.
- Feature mismatch remains advisory while fixed constraints remain mandatory.
- Buyer caps and seller floors stay out of graph prompts and public discovery.
- Persisted RFQ selection survives restart and rechecks stock and hard constraints.
- A selection cannot be reused for another need/buyer.
- Above-cap asking prices remain quote-required until affordable quotes unseal.
- API entry point connects discovery to RFQ creation.
- End-to-end sealed quotes, negotiation, acceptance, test release, and history.
- Purchase features are snapshotted at acceptance, unaffected by later seller edits.
- Purchase history remains owner-scoped; graph outages are explicitly reported.
- Retryable history delivery and acknowledgment deduplication.

Additional checks: `pip check` passed; `git diff --check` passed; all 76 supplied
manifest hashes match; the notebook's embedded graph runtime matches the source.

The two skipped tests require a live Neo4j instance. Live Ollama inference,
Neo4j projection against a running server, confidence calibration, and a
Kaggle-hosted run were not verified. Payments remain simulated. The Neo4j worker
is supplied as an explicit command; no deployment or recurring schedule was created.
