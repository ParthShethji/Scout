-- Stripe hackathon additions. Buyers live in buyer_agents (buyer_id); sellers live in agents (agent_id).
SET search_path TO marketplace, public, extensions;
ALTER TABLE buyer_agents ADD COLUMN IF NOT EXISTS stripe_customer_id TEXT;
ALTER TABLE agents ADD COLUMN IF NOT EXISTS stripe_account_id TEXT;
CREATE TABLE IF NOT EXISTS stripe_objects (
 kind TEXT NOT NULL, key TEXT NOT NULL UNIQUE, object_id TEXT NOT NULL, payload JSONB, created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS agent_payments (
 payment_intent_id TEXT PRIMARY KEY, buyer_id TEXT NOT NULL, approval_id TEXT NOT NULL UNIQUE, task_id TEXT, merchant TEXT NOT NULL,
 merchant_account_id TEXT, amount_paise INTEGER NOT NULL, amount_cents INTEGER NOT NULL, fee_cents INTEGER NOT NULL DEFAULT 0,
 status TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now(), refunded_at TIMESTAMPTZ
);
ALTER TABLE stripe_objects ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent_payments ENABLE ROW LEVEL SECURITY;
