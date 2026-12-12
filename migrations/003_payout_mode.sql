-- P1: ledger payouts (SCOUT_PAYOUT_MODE=ledger, the default). Idempotent: safe to re-run.
--
-- Scout charges the buyer on its own platform account and records each payee's share in its own ledger, because the
-- hackathon sandbox is an India account where Connect seller accounts can never receive transfers.
--
-- agent_payments column mapping by mode:
--   column               connect (existing rows)              ledger
--   currency             'usd' (this default backfills them)  'inr'
--   amount_paise         INR paise approved                   INR paise approved (the same)
--   amount_cents         USD cents charged (paise / rate)     INR paise charged (Stripe's minor unit for inr)
--   merchant_account_id  the payee's Connect account          NULL (no Connect account)
--   fee_cents            application fee, USD cents           0 (the fee lives in the payout row)
-- Read amount_cents together with currency. wallet_balance reads amount_paise only, so it is unaffected.
--
-- Payout rows live in stripe_objects (kind 'payout', key 'payout:{approval_id}'), payload
-- {payee, payee_kind, payee_name, gross_paise, fee_paise, net_paise, status: pending|reversed, approval_id, task_id},
-- written in the same transaction as the agent_payments row. See marketplace/payments/payouts.py.
SET search_path TO marketplace, public, extensions;
ALTER TABLE agent_payments ADD COLUMN IF NOT EXISTS currency TEXT NOT NULL DEFAULT 'usd';
CREATE INDEX IF NOT EXISTS stripe_objects_payout_payee ON stripe_objects ((payload->>'payee')) WHERE kind = 'payout';
