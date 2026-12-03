# Edge-case inventory

Catalog records and domain fixtures jointly cover these cases. Main seeds contain sellers/listings only; lifecycle cases are constructed by the named tests.

| Case | Fixture / verification |
|---|---|
| Private floor just over hard cap | l000; discovery eligibility tests |
| Asking price over cap, eligible seller floor | l007; affordability only after unseal test |
| Rail mismatch | l028 accepts crypto only; rail validation test |
| Suspended seller | a58; active-only filter test |
| Probation seller | a59; exploration test |
| Different seller city | cross-city seeds; location relaxation |
| Undeliverable to buyer | l021 ships only to Delhi |
| Multiple sellers with one owner | every pair of agents shares owner; diversity test |
| New active seller | each tenth agent; exploration test |
| Injected instructions | l035; paired mutation leaves ranking unchanged |
| Keyword stuffing | l042; description excluded from embedding input |
| Out of stock | l014 |
| Suspiciously cheap listing | l049; percentile price-fit penalty |
| Parent-category relaxation | test_parent_category_relaxation |
| 10% target relaxation, hard-cap clamp | test_10_percent_relaxation_never_exceeds_cap |
| Expired buyer limits | test_expired_and_budget_text; unpaid agreement expiry |
| Expired quote / late response | quote_expiry and minimum/late quote tests |
| Too few quotes | test_minimum_quotes_and_late_quotes |
| Duplicate / conflicting settlement | release idempotency; conflicting amount; no release+refund |
| Competing winner selection | test_competing_acceptance |
| Counterparty pressure to overspend | test_limits_even_under_pressure |
| Reservation-price probing | test_probe_limit |
| Thread privacy | test_model_inputs_have_no_private_bounds_or_cross_thread_messages |
| Dispute blocks timeout | test_disputed_stays_held |
| Human spend approval | test_human_approval_threshold |
