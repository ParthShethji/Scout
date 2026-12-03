"""Live HCS mirror on Hedera TESTNET. Opt-in: SCOUT_LIVE_HEDERA=1 (spends ~0.01 HBAR of operator fees).

Posts two audit events through the real worker, then reads them back from the
public mirror node and checks the hash and privacy of what landed on chain.
"""
import base64
import json
import os
import time
from datetime import datetime, timezone

import httpx
import pytest

pytestmark = pytest.mark.skipif(os.environ.get('SCOUT_LIVE_HEDERA') != '1',
                                reason='live Hedera testnet checks are opt-in (SCOUT_LIVE_HEDERA=1)')


def test_worker_posts_and_mirror_returns_messages():
    from marketplace.db import event, isolated_database
    from marketplace.hcs_mirror import delivery_status, mirror_events
    from marketplace.onchain.escrow_config import account_from_env
    from marketplace.onchain.hcs import HederaHcsClient, event_digest, load_topic

    topic = load_topic()
    clock = lambda: datetime.now(timezone.utc)
    client = HederaHcsClient(topic, account_from_env('HEDERA_OPERATOR'))
    try:
        with isolated_database() as db:
            with db.tx() as c:
                ids = [event(c, 'deal-live-hcs', 'deal.agreed', {'listing_id': 'cake-crumbs-1'}, clock()),
                       event(c, 'deal-live-hcs', 'settlement.hold',
                             {'amount': 205000, 'currency': 'INR', 'status': 'HELD', 'test_mode': True,
                              'delivery_address': 'never on chain', 'phone': '+919876543210'}, clock())]
                rows = {r['event_id']: r for r in c.all('SELECT * FROM events WHERE aggregate_id=?', ('deal-live-hcs',))}
            assert mirror_events(db, client, clock, topic) == {'sent': 2, 'recovered': 0, 'failed': 0, 'skipped': 0}
            assert mirror_events(db, client, clock, topic)['sent'] == 0
            status = delivery_status(db, ids)
    finally:
        client.close()
    for eid in ids:
        delivery = status[eid]['delivery']
        print(eid, delivery['sequence_number'], delivery['hashscan'])
        body = None
        for _ in range(10):
            response = httpx.get(f"https://testnet.mirrornode.hedera.com/api/v1/topics/{topic}/messages/"
                                 f"{delivery['sequence_number']}", timeout=15)
            if response.status_code == 200:
                body = response.json()
                break
            time.sleep(2)
        assert body is not None
        raw = base64.b64decode(body['message'])
        message = json.loads(raw)
        assert message['eid'] == eid and message['sha256'] == event_digest(rows[eid])
        assert b'never on chain' not in raw and b'9876543210' not in raw and b'phone' not in raw
        assert delivery['consensus_timestamp'] == body['consensus_timestamp']
