-- PostgreSQL 16+; amounts are integer INR paise, timestamps are UTC ISO strings.
CREATE SCHEMA IF NOT EXISTS extensions;
CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA extensions;
CREATE EXTENSION IF NOT EXISTS ltree WITH SCHEMA extensions;
CREATE SCHEMA IF NOT EXISTS marketplace;
REVOKE ALL ON SCHEMA marketplace FROM PUBLIC;
SET search_path TO marketplace, public, extensions;
CREATE TABLE IF NOT EXISTS categories (path ltree PRIMARY KEY CHECK(nlevel(path)=3));
CREATE TABLE IF NOT EXISTS agents (
 agent_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, name TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('active','probation','suspended')),
 completed_deals INTEGER NOT NULL CHECK(completed_deals>=0), disputed_deals INTEGER NOT NULL CHECK(disputed_deals>=0),
 avg_rating REAL NOT NULL CHECK(avg_rating BETWEEN 0 AND 5), avg_response_secs REAL NOT NULL CHECK(avg_response_secs>0)
);
CREATE TABLE IF NOT EXISTS buyer_agents (buyer_id TEXT PRIMARY KEY, name TEXT NOT NULL, taste_profile JSONB NOT NULL);
CREATE TABLE IF NOT EXISTS listings (
 listing_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL REFERENCES agents(agent_id), title TEXT NOT NULL, description TEXT NOT NULL,
 category ltree NOT NULL REFERENCES categories(path), attributes JSONB NOT NULL,
 price BIGINT NOT NULL CHECK(price>0), min_acceptable_price BIGINT NOT NULL CHECK(min_acceptable_price>0 AND min_acceptable_price<=price),
 stock INTEGER NOT NULL CHECK(stock>=0), city TEXT NOT NULL, ships_to JSONB NOT NULL,
 accepted_rails JSONB NOT NULL, embedding vector(64) NOT NULL
);
CREATE TABLE IF NOT EXISTS needs (need_id TEXT PRIMARY KEY, buyer_id TEXT NOT NULL REFERENCES buyer_agents(buyer_id), payload JSONB NOT NULL, parsed JSONB NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rfqs (rfq_id TEXT PRIMARY KEY, need_id TEXT NOT NULL REFERENCES needs(need_id), deadline TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('SEALED','OPEN','INCOMPLETE','CLOSED')), min_quotes INTEGER NOT NULL, seed INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS rfq_candidates (rfq_id TEXT NOT NULL REFERENCES rfqs(rfq_id), listing_id TEXT NOT NULL REFERENCES listings(listing_id), PRIMARY KEY(rfq_id,listing_id));
CREATE TABLE IF NOT EXISTS quotes (quote_id TEXT PRIMARY KEY, rfq_id TEXT NOT NULL, listing_id TEXT NOT NULL, payload JSONB NOT NULL, received_at TEXT NOT NULL, FOREIGN KEY(rfq_id,listing_id) REFERENCES rfq_candidates(rfq_id,listing_id), UNIQUE(rfq_id,listing_id));
CREATE TABLE IF NOT EXISTS threads (thread_id TEXT PRIMARY KEY, rfq_id TEXT NOT NULL REFERENCES rfqs(rfq_id), listing_id TEXT NOT NULL REFERENCES listings(listing_id), status TEXT NOT NULL CHECK(status IN ('NEGOTIATING','AGREED','LOST','EXHAUSTED','TIMEOUT')), turns INTEGER NOT NULL DEFAULT 0, current_offer JSONB NOT NULL, UNIQUE(rfq_id,listing_id));
CREATE TABLE IF NOT EXISTS messages (message_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES threads(thread_id), role TEXT NOT NULL CHECK(role IN ('buyer','seller','system')), text TEXT NOT NULL, offer JSONB, acceptable INTEGER, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS deals (deal_id TEXT PRIMARY KEY, need_id TEXT NOT NULL UNIQUE REFERENCES needs(need_id), thread_id TEXT NOT NULL UNIQUE REFERENCES threads(thread_id), listing_id TEXT NOT NULL REFERENCES listings(listing_id), state TEXT NOT NULL CHECK(state IN ('AGREED','HELD','CONFIRMED','RELEASED','DISPUTED','TIMEOUT')), amount BIGINT NOT NULL CHECK(amount>0), rail TEXT NOT NULL CHECK(rail IN ('razorpay','crypto')), currency TEXT NOT NULL CHECK(currency='INR'), delivery_deadline TEXT NOT NULL, approved INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS settlement_operations (deal_id TEXT NOT NULL REFERENCES deals(deal_id), operation TEXT NOT NULL CHECK(operation IN ('hold','release','refund')), amount BIGINT NOT NULL, result JSONB NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY(deal_id,operation));
CREATE TABLE IF NOT EXISTS events (event_id TEXT PRIMARY KEY, aggregate_id TEXT NOT NULL, kind TEXT NOT NULL, payload JSONB NOT NULL, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS listings_category_idx ON listings USING gist(category);
CREATE INDEX IF NOT EXISTS events_aggregate_idx ON events(aggregate_id,created_at);
CREATE OR REPLACE FUNCTION reject_event_mutation() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog AS $$ BEGIN RAISE EXCEPTION 'events are append-only'; END $$;
DROP TRIGGER IF EXISTS events_append_only ON events;
CREATE TRIGGER events_append_only BEFORE UPDATE OR DELETE ON events FOR EACH ROW EXECUTE FUNCTION reject_event_mutation();

-- Backend-owned tables. No browser Data API privileges or permissive policies.
ALTER TABLE categories ENABLE ROW LEVEL SECURITY;
ALTER TABLE agents ENABLE ROW LEVEL SECURITY;
ALTER TABLE buyer_agents ENABLE ROW LEVEL SECURITY;
ALTER TABLE listings ENABLE ROW LEVEL SECURITY;
ALTER TABLE needs ENABLE ROW LEVEL SECURITY;
ALTER TABLE rfqs ENABLE ROW LEVEL SECURITY;
ALTER TABLE rfq_candidates ENABLE ROW LEVEL SECURITY;
ALTER TABLE quotes ENABLE ROW LEVEL SECURITY;
ALTER TABLE threads ENABLE ROW LEVEL SECURITY;
ALTER TABLE messages ENABLE ROW LEVEL SECURITY;
ALTER TABLE deals ENABLE ROW LEVEL SECURITY;
ALTER TABLE settlement_operations ENABLE ROW LEVEL SECURITY;
ALTER TABLE events ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON ALL TABLES IN SCHEMA marketplace FROM PUBLIC;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA marketplace FROM PUBLIC;
CREATE INDEX IF NOT EXISTS listings_agent_id_idx ON listings(agent_id);
CREATE INDEX IF NOT EXISTS needs_buyer_id_idx ON needs(buyer_id);
CREATE INDEX IF NOT EXISTS rfqs_need_id_idx ON rfqs(need_id);
CREATE INDEX IF NOT EXISTS rfq_candidates_listing_id_idx ON rfq_candidates(listing_id);
CREATE INDEX IF NOT EXISTS threads_listing_id_idx ON threads(listing_id);
CREATE INDEX IF NOT EXISTS messages_thread_id_idx ON messages(thread_id);
CREATE INDEX IF NOT EXISTS deals_listing_id_idx ON deals(listing_id);
CREATE INDEX IF NOT EXISTS deals_pending_deadline_idx ON deals(delivery_deadline) WHERE state IN ('AGREED','HELD');
