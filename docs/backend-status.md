# Backend status

Frontend is deferred. Backend code, Supabase schema and seed are in place.

## Verified cloud state

- Project `byrrqhxvmvjezvrkhdnl`, `agent-negotiation-marketplace`, Mumbai, healthy.
- Creation cost confirmed by Supabase: $0/month.
- 60 sellers, 300 listings, 7 three-level categories.
- pgvector 0.8.2 and ltree 1.3 enabled; vector cosine self-distance verified as zero.
- PostgreSQL category subtree, delivery, rail and budget filters executed successfully.
- All 13 marketplace tables have RLS enabled in a private schema.
- `anon` and `authenticated` have no schema usage privilege.
- Security advisor reports only informational RLS-without-policy notices for these intentionally private backend tables: https://supabase.com/docs/guides/database/database-linter?lint=0008_rls_enabled_no_policy

## Backend validation

**32 tests pass against PostgreSQL**, including mandatory configuration and scratch-schema cleanup checks. Two separate demo runs each complete release and refund paths. Core domain and HTTP endpoint tests cover filters, sealed RFQs, quote expiry, probing limits, private prompt boundaries, isolated histories, concurrent acceptance, spend approval, release/refund/retry/conflict, dispute holds, unpaid-deal expiry and restart persistence. Evaluation and virtual-clock release/refund reports are in `reports/`.

Performance advisor reports informational unused-index notices on this freshly seeded database; no application workload has run there yet. Reference: https://supabase.com/docs/guides/database/database-linter?lint=0005_unused_index

## Remaining integration limits

- The Python backend connected to Supabase successfully on 2026-10-07. Both release and timeout-refund demos completed against cloud PostgreSQL; see `reports/demo-supabase.json`. Payments and agents still use mocks.
- Optional Ollama adapter has contract tests but no live model run; embedding search uses a deterministic token-vector mock.
- Razorpay remains a test mock; no test credentials or Route entitlement have been supplied.
- The backend must run for automatic timeout sweeps. No always-on cloud API/worker hosting is set up.
- The API is local/single-operator, without authentication, per prototype scope.

These limits must not be reported as fully verified live LLM or payment integrations.

## PostgreSQL-only configuration

The SQLite fallback and local Docker database setup have been removed. `DATABASE_URL` is required. Tests and evaluation create isolated `marketplace_test_*` schemas on the configured PostgreSQL database, then remove only those schemas. Historical local demo reports remain as prior-run evidence.
