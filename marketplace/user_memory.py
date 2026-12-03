"""Owner-scoped history and retryable, idempotent Neo4j purchase projection."""
from collections import defaultdict
from commerce.models import UserContext, Preference
from marketplace.db import loads, event


def context_from_purchases(buyer_id, category, rows):
    evidence = defaultdict(list)
    relevant = [r for r in rows if r['category'] == category]
    for r in relevant:
        for attribute in r['features']:
            evidence[attribute].append('purchase:' + r['deal_id'])
    return UserContext(user_id=buyer_id, default_region='IN',
        categories=sorted({r['category'] for r in rows}),
        preferences=[Preference(attribute=a, weight=0.1 * len(ids), evidence=ids)
                     for a, ids in sorted(evidence.items())],
        similar_purchases=[{'product_id': r['listing_id'], 'deal_id': r['deal_id']}
                           for r in relevant[:5]])


class EventMemory:
    """Deterministic mode: committed purchase events, never fictional default history."""
    def __init__(self, db): self.db = db

    def purchases(self, buyer_id):
        with self.db.tx() as c:
            rows = c.all("SELECT payload FROM events WHERE kind='graph.purchase_ready' "
                         "AND payload->>'buyer_id'=? ORDER BY created_at DESC,event_id LIMIT 200", (buyer_id,))
        return [{k: v for k, v in loads(r['payload']).items() if k not in {'amount', 'currency'}} for r in rows]

    def context(self, buyer_id, category, query):
        return context_from_purchases(buyer_id, category, self.purchases(buyer_id))


class Neo4jMemory:
    """Canonical buyer/listing IDs; one Purchase node per deal preserves repeats."""
    def __init__(self, uri, username, password, bindings=None):
        from neo4j import GraphDatabase
        self.driver = GraphDatabase.driver(uri, auth=(username, password))
        self.bindings = dict(bindings or {})

    def initialize(self):
        with self.driver.session() as s:
            for label in ('CommerceUser', 'CommerceProduct', 'CommercePurchase'):
                s.run(f'CREATE CONSTRAINT IF NOT EXISTS FOR (n:{label}) REQUIRE n.id IS UNIQUE').consume()

    def apply(self, payload):
        with self.driver.session() as s:
            s.execute_write(lambda tx: tx.run('''
                MERGE (u:CommerceUser {id:$buyer_id})
                MERGE (p:CommerceProduct {id:$listing_id})
                MERGE (e:CommercePurchase {id:$deal_id})
                ON CREATE SET e.category=$category, e.features=$features,
                    e.amount=$amount, e.currency=$currency, e.completed_at=$completed_at
                MERGE (u)-[:MADE_PURCHASE]->(e)
                MERGE (e)-[:OF_PRODUCT]->(p)
                ''', **payload).consume())

    def purchases(self, buyer_id):
        with self.driver.session() as s:
            rows = s.run('''MATCH (:CommerceUser {id:$buyer_id})-[:MADE_PURCHASE]->
                (e:CommercePurchase)-[:OF_PRODUCT]->(p:CommerceProduct)
                RETURN e.id AS deal_id, p.id AS listing_id, e.category AS category,
                    e.features AS features, e.completed_at AS completed_at
                ORDER BY completed_at DESC, deal_id LIMIT 200''', buyer_id=buyer_id)
            purchases = [r.data() for r in rows]
            legacy_id = self.bindings.get(buyer_id)
            if legacy_id:
                legacy = s.run('''MATCH (:User {id:$uid})-[e:PURCHASED]->(p:Product)
                    -[:IN_CATEGORY]->(c:Category)
                    OPTIONAL MATCH (p)-[:HAS_ATTRIBUTE]->(a:Attribute)
                    RETURN p.id AS product_id, c.id AS category,
                        collect(DISTINCT a.name) AS features, e.purchased_at AS completed_at
                    ORDER BY completed_at DESC, product_id LIMIT 200''', uid=legacy_id)
                purchases += [dict(deal_id='legacy:' + r['product_id'],
                    listing_id='legacy:' + r['product_id'], category=r['category'],
                    features=r['features'], completed_at=r['completed_at']) for r in legacy]
            return purchases

    def context(self, buyer_id, category, query):
        context = context_from_purchases(buyer_id, category, self.purchases(buyer_id))
        legacy_id = self.bindings.get(buyer_id)
        if legacy_id:
            # Explicit server-owned binding to the original user-graph schema.
            # Only this user's reviews contribute; raw text is not needed.
            with self.driver.session() as s:
                rows = s.run('''MATCH (:User {id:$uid})-[:WROTE]->(r:Review)-[:ABOUT]->
                    (:Product)-[:IN_CATEGORY]->(:Category {id:$category})
                    MATCH (r)-[m:MENTIONS]->(a:Attribute)
                    RETURN a.name AS attribute, r.id AS review_id,
                        r.rating AS rating, m.sentiment AS sentiment, m.confidence AS confidence''',
                    uid=legacy_id, category=category)
                for row in rows:
                    scale = 1.0 if row['rating'] >= 4 or row['sentiment'] < 0 else .25
                    context.preferences.append(Preference(attribute=row['attribute'],
                        weight=row['sentiment'] * row['confidence'] * scale,
                        evidence=['review:' + row['review_id']]))
        merged = {}
        for preference in context.preferences:
            if preference.attribute not in merged:
                merged[preference.attribute] = preference.model_copy(deep=True)
            else:
                merged[preference.attribute].weight += preference.weight
                merged[preference.attribute].evidence.extend(preference.evidence)
        context.preferences = sorted(merged.values(), key=lambda p: (-p.weight, p.attribute))
        return context

    def close(self): self.driver.close()


class FixtureMemory:
    """Explicit server-owned ID mapping for standalone graph fixture history.

    Intended for tests/demos only. No automatic buyer-demo -> user_demo alias.
    """
    def __init__(self, root, bindings):
        from commerce.graph import CSVGraph
        from commerce.search import SearchIndex, SmokeEncoder
        from commerce.taxonomy import HierarchicalGraph
        self.graph = CSVGraph(root)
        self.index = SearchIndex(HierarchicalGraph(self.graph), SmokeEncoder())
        self.bindings = dict(bindings)

    def context(self, buyer_id, category, query):
        from commerce.pipeline import build_context
        uid = self.bindings.get(buyer_id)
        if not uid: return UserContext(user_id=buyer_id, default_region='IN')
        result = build_context(self.graph, self.index, uid, category, query)
        # Historical amounts are unnecessary for personalization and stay private.
        return result.model_copy(update={'user_id': buyer_id, 'typical_price': None,
                                        'similar_purchases': []})

    def purchases(self, buyer_id): return []


def reserve_purchase(c, deal, now):
    from marketplace.user_graph import attributes_to_features
    row = c.one('SELECT buyer_id,parsed FROM needs WHERE need_id=?', (deal['need_id'],))
    meta = loads(row['parsed']).get('user_graph')
    if not meta: return
    listing = c.one('SELECT attributes,category FROM listings WHERE listing_id=?', (deal['listing_id'],))
    from marketplace.category_registry import graph_category
    event(c, deal['deal_id'], 'graph.purchase_reserved', dict(deal_id=deal['deal_id'],
        buyer_id=row['buyer_id'], listing_id=deal['listing_id'], category=graph_category(listing['category']),
        features=attributes_to_features(loads(listing['attributes'])), amount=deal['amount'],
        currency=deal['currency'], completed_at=now.isoformat()), now)


def enqueue_purchase(c, deal, now):
    reserved = c.one("SELECT payload FROM events WHERE aggregate_id=? AND kind='graph.purchase_reserved'",
                     (deal['deal_id'],))
    if reserved:
        payload = loads(reserved['payload'])
        payload['completed_at'] = now.isoformat()
        event(c, deal['deal_id'], 'graph.purchase_ready', payload, now)


def sync_purchases(db, sink, clock, limit=100):
    # No database transaction or lock is held over the external graph call.
    with db.tx() as c:
        pending = c.all("SELECT e.aggregate_id,e.payload FROM events e WHERE e.kind='graph.purchase_ready' "
            "AND NOT EXISTS (SELECT 1 FROM events a WHERE a.aggregate_id=e.aggregate_id "
            "AND a.kind='graph.purchase_synced') ORDER BY e.created_at,e.event_id LIMIT ?", (limit,))
    synced = failed = 0
    for row in pending:
        try:
            sink.apply(loads(row['payload']))
        except Exception:
            failed += 1
            continue
        # A crash before acknowledgment replays the same deal ID safely.
        with db.tx() as c:
            if not c.one("SELECT event_id FROM events WHERE aggregate_id=? AND kind='graph.purchase_synced'",
                         (row['aggregate_id'],)):
                event(c, row['aggregate_id'], 'graph.purchase_synced', {}, clock())
        synced += 1
    return {'synced': synced, 'failed': failed}
