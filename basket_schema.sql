-- Additive backend-private basket storage. Apply explicitly with marketplace init.
-- One active aggregate per canonical owner. Revisions and events share one transaction.
CREATE TABLE IF NOT EXISTS baskets (
    owner_id TEXT PRIMARY KEY,
    basket_id TEXT UNIQUE NOT NULL,
    revision BIGINT NOT NULL DEFAULT 0 CHECK (revision >= 0),
    state JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS basket_events (
    basket_id TEXT NOT NULL REFERENCES baskets(basket_id),
    sequence BIGINT NOT NULL,
    kind TEXT NOT NULL,
    payload JSONB NOT NULL,
    PRIMARY KEY (basket_id, sequence)
);
ALTER TABLE baskets ENABLE ROW LEVEL SECURITY;
ALTER TABLE basket_events ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON baskets, basket_events FROM PUBLIC;
DROP TRIGGER IF EXISTS basket_events_append_only ON basket_events;
CREATE TRIGGER basket_events_append_only BEFORE UPDATE OR DELETE ON basket_events
    FOR EACH ROW EXECUTE FUNCTION reject_event_mutation();
