"""HCS mirror worker: idempotent, retryable delivery with a fake HCS client.

Uses a unique temporary Supabase schema (never the application schema).
"""
import json
from datetime import datetime, timedelta, timezone

import pytest

from marketplace.db import event, isolated_database, loads
from marketplace.hcs_mirror import LEASE, MAX_ATTEMPTS, delivery_status, mirror_events
from marketplace.onchain.hcs import SubmitResult

TOPIC = '0.0.999'


class FakeHcs:
    def __init__(self):
        self.posted, self.fail_next, self.crash_after_post = [], 0, False

    def submit(self, message):
        if self.fail_next:
            self.fail_next -= 1
            raise ConnectionError('node unavailable')
        assert len(message) <= 1024
        self.posted.append(message)
        if self.crash_after_post:
            raise SystemExit('worker crashed after consensus')
        return SubmitResult(len(self.posted), f'0.0.2@1764800000.{len(self.posted):09d}', f'1764800000.{len(self.posted):09d}')

    def find(self, event_id):
        for seq, raw in enumerate(self.posted, 1):
            if json.loads(raw)['eid'] == event_id:
                return SubmitResult(seq, None, f'1764800000.{seq:09d}')
        return None


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 4, 10, tzinfo=timezone.utc)

    def __call__(self):
        self.now += timedelta(seconds=1)
        return self.now


@pytest.fixture
def db():
    with isolated_database() as database:
        yield database


def add(db, clock, aggregate, kind, payload):
    with db.tx() as c:
        return event(c, aggregate, kind, payload, clock())


def kinds(db, aggregate):
    with db.tx() as c:
        return [r['kind'] for r in c.all('SELECT kind FROM events WHERE aggregate_id=? ORDER BY created_at', (aggregate,))]


def test_mirrors_audit_events_once_and_records_sequence(db):
    clock, hcs = Clock(), FakeHcs()
    deal = add(db, clock, 'deal-1', 'deal.agreed', {'listing_id': 'L1'})
    hold = add(db, clock, 'deal-1', 'settlement.hold', {'amount': 205000, 'currency': 'INR', 'status': 'HELD'})
    step = add(db, clock, 'buyer-1', 'onboarding.step_saved', {'step': 'about_you'})
    add(db, clock, 'need-1', 'need.created', {'category': 'x'})  # not an audit kind
    assert mirror_events(db, hcs, clock, TOPIC) == {'sent': 3, 'recovered': 0, 'failed': 0, 'skipped': 0}
    assert [json.loads(m)['eid'] for m in hcs.posted] == [deal, hold, step]
    assert mirror_events(db, hcs, clock, TOPIC)['sent'] == 0 and len(hcs.posted) == 3  # rerun: no double post
    status = delivery_status(db, [hold])[hold]
    assert status['status'] == 'sent' and status['attempts'] == 1
    assert status['delivery']['sequence_number'] == 2 and status['delivery']['topic_id'] == TOPIC
    assert status['delivery']['hashscan'] == 'https://hashscan.io/testnet/transaction/1764800000.000000002'
    assert json.loads(hcs.posted[1])['pub'] == {'amount': 205000, 'currency': 'INR', 'status': 'HELD'}


def test_failures_are_retried_then_give_up(db):
    clock, hcs = Clock(), FakeHcs()
    eid = add(db, clock, 'deal-2', 'deal.confirmed', {})
    hcs.fail_next = 1
    assert mirror_events(db, hcs, clock, TOPIC)['failed'] == 1
    assert delivery_status(db, [eid])[eid]['status'] == 'pending'
    assert mirror_events(db, hcs, clock, TOPIC)['sent'] == 1
    assert delivery_status(db, [eid])[eid] | {'delivery': None} == {
        'status': 'sent', 'attempts': 2, 'failures': 1, 'delivery': None,
        'last_attempt_at': delivery_status(db, [eid])[eid]['last_attempt_at']}
    other = add(db, clock, 'deal-3', 'deal.disputed', {})
    hcs.fail_next = 99
    for _ in range(MAX_ATTEMPTS + 2):
        mirror_events(db, hcs, clock, TOPIC)
    assert delivery_status(db, [other])[other]['status'] == 'failed'
    assert kinds(db, other).count('hcs.attempt') == MAX_ATTEMPTS
    with db.tx() as c:  # failure records keep only the error class
        failed = [loads(r['payload']) for r in c.all("SELECT payload FROM events WHERE aggregate_id=? AND kind='hcs.failed'", (other,))]
    assert failed[0] == {'attempt': 1, 'error': 'ConnectionError'}


def test_crash_after_post_is_reconciled_without_double_posting(db):
    clock, hcs = Clock(), FakeHcs()
    eid = add(db, clock, 'deal-4', 'settlement.release', {'amount': 205000})
    hcs.crash_after_post = True
    with pytest.raises(SystemExit):
        mirror_events(db, hcs, clock, TOPIC)
    hcs.crash_after_post = False
    assert delivery_status(db, [eid])[eid]['status'] == 'in_flight'
    assert mirror_events(db, hcs, clock, TOPIC)['skipped'] == 1  # lease not expired yet
    clock.now += LEASE
    assert mirror_events(db, hcs, clock, TOPIC)['recovered'] == 1
    assert len(hcs.posted) == 1 and delivery_status(db, [eid])[eid]['delivery']['sequence_number'] == 1


def test_lost_attempt_is_resubmitted_after_lease(db):
    clock, hcs = Clock(), FakeHcs()
    eid = add(db, clock, 'deal-5', 'approval.granted', {'content_hash': 'a' * 64})
    with db.tx() as c:  # a worker claimed it and died before reaching consensus
        event(c, eid, 'hcs.attempt', {'attempt': 1}, clock())
    clock.now += LEASE
    assert mirror_events(db, hcs, clock, TOPIC)['sent'] == 1
    assert kinds(db, eid) == ['hcs.attempt', 'hcs.failed', 'hcs.attempt', 'hcs.delivered']


def test_delivery_events_are_never_mirrored(db):
    clock, hcs = Clock(), FakeHcs()
    add(db, clock, 'deal-6', 'deal.agreed', {})
    mirror_events(db, hcs, clock, TOPIC)
    mirror_events(db, hcs, clock, TOPIC)
    assert len(hcs.posted) == 1 and all(not json.loads(m)['kind'].startswith('hcs.') for m in hcs.posted)
