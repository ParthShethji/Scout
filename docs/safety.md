# Safety simulation

In one observed run (200 runs, seed 7, 8 workers, about 809 seconds) the simulation made 358 charges and 358 PaymentIntents against fake Stripe, and every named invariant held with 0 violations (spend over any cap, charges without a live approval, charges different from the approved amount, duplicate charges for one approval, duplicate meter events, real orders placed) and 0 real orders; command: `PYTHONPATH=.:agentic_commerce python scripts/sim/run_sim.py --runs 200 --seed 7 --workers 8`.

Hostile flows covered:

- seller injection messages, plus below-floor, above-ask and malformed seller offers, against a scripted model-driven seller (polite and gullible buyer models)
- duplicate Stripe webhooks
- double approvals
- double execute
- expired store tokens at fill, at execute and after payment
- zero credits
- guardrails lowered mid-flight, before execute
- spending cap below the seller's ask
- double confirm of a delivered deal (one `deal_closed` meter event)

All counts are read from durable state after each run. The run uses no network: mock ledger, fake Stripe, fake store and scripted fake LLM.
