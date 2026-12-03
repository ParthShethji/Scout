"""Mirror append-only audit events to the HCS topic. Run: python -m marketplace.hcs_mirror

Retryable and idempotent like sync_history.py. Delivery state lives in the same
append-only events table (aggregate_id = source event_id), so no schema change:
  hcs.attempt   claimed before submitting (one open attempt at a time)
  hcs.failed    submit raised; counts towards max_attempts
  hcs.delivered sequence number, consensus timestamp and HashScan link
An attempt left open by a crash is reconciled against the mirror node before any
resubmission, so a rerun never double-posts a message it can see on the topic.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from marketplace.db import event, loads
from marketplace.onchain.hcs import build_message, message_link

MIRRORED_PREFIXES = ('deal.', 'settlement.', 'dispute.', 'approval.', 'onboarding.', 'escrow.', 'x402.',
                     'quote.', 'identity.', 'negotiation.', 'policy.', 'zepto.', 'plan.')
STATE_KINDS = ('hcs.attempt', 'hcs.failed', 'hcs.delivered')
MAX_ATTEMPTS = 5
LEASE = timedelta(minutes=2)  # an open attempt older than this is presumed crashed


def _mirrored_clause():
    return '(' + ' OR '.join('e.kind LIKE ?' for _ in MIRRORED_PREFIXES) + ')', [p + '%' for p in MIRRORED_PREFIXES]


def _state(c, event_id):
    rows = c.all('SELECT kind,payload,created_at FROM events WHERE aggregate_id=? AND kind IN (?,?,?) '
                 'ORDER BY created_at,event_id', (event_id, *STATE_KINDS))
    delivered = next((loads(r['payload']) for r in rows if r['kind'] == 'hcs.delivered'), None)
    attempts = [r for r in rows if r['kind'] == 'hcs.attempt']
    failures = sum(r['kind'] == 'hcs.failed' for r in rows)
    if delivered:
        status = 'sent'
    elif len(attempts) > failures:
        status = 'in_flight'
    elif failures >= MAX_ATTEMPTS:
        status = 'failed'
    else:
        status = 'pending'
    return {'status': status, 'attempts': len(attempts), 'failures': failures, 'delivery': delivered,
            'last_attempt_at': attempts[-1]['created_at'] if attempts else None}


def delivery_status(db, event_ids):
    """Read-only view for the UI: {event_id: {status, attempts, delivery}}."""
    with db.tx() as c:
        return {eid: _state(c, eid) for eid in event_ids}


def _deliver(c, row, result, topic_id, clock):
    if c.one("SELECT 1 AS x FROM events WHERE aggregate_id=? AND kind='hcs.delivered'", (row['event_id'],)):
        return
    event(c, row['event_id'], 'hcs.delivered', {
        'topic_id': topic_id, 'sequence_number': result.sequence_number,
        'consensus_timestamp': result.consensus_timestamp, 'transaction_id': result.transaction_id,
        'source_kind': row['kind'], 'hashscan': message_link(topic_id, result.consensus_timestamp)}, clock())


def mirror_events(db, client, clock, topic_id, limit=100):
    """Post pending audit events to HCS. Returns counts; never raises for a single bad event."""
    clause, params = _mirrored_clause()
    with db.tx() as c:
        pending = c.all(f"SELECT e.event_id,e.aggregate_id,e.kind,e.payload,e.created_at FROM events e WHERE {clause} "
                        "AND NOT EXISTS (SELECT 1 FROM events d WHERE d.aggregate_id=e.event_id AND d.kind='hcs.delivered') "
                        "AND (SELECT count(*) FROM events f WHERE f.aggregate_id=e.event_id AND f.kind='hcs.failed') < ? "
                        "ORDER BY e.created_at,e.event_id LIMIT ?", (*params, MAX_ATTEMPTS, limit))
    counts = {'sent': 0, 'recovered': 0, 'failed': 0, 'skipped': 0}
    for row in pending:
        eid = row['event_id']
        with db.tx() as c:
            state = _state(c, eid)
        if state['status'] == 'in_flight':
            started = datetime.fromisoformat(state['last_attempt_at'])
            if clock() - started < LEASE:
                counts['skipped'] += 1  # another worker may still be submitting it
                continue
            try:
                found = client.find(eid)
            except Exception:
                counts['failed'] += 1  # cannot prove absence; retry later rather than risk a duplicate
                continue
            with db.tx() as c:
                if found:
                    _deliver(c, row, found, topic_id, clock)
                    counts['recovered'] += 1
                    continue
                event(c, eid, 'hcs.failed', {'attempt': state['attempts'], 'error': 'lost_in_flight'}, clock())
                if state['failures'] + 1 >= MAX_ATTEMPTS:
                    counts['failed'] += 1
                    continue
        elif state['status'] != 'pending':
            continue
        message = build_message(row)
        with db.tx() as c:  # claim under the schema's advisory lock
            fresh = _state(c, eid)
            if fresh['status'] != 'pending':
                counts['skipped'] += 1
                continue
            attempt = fresh['attempts'] + 1
            event(c, eid, 'hcs.attempt', {'attempt': attempt}, clock())
        try:
            result = client.submit(message)
        except Exception as exc:  # error class only: messages may echo request content
            with db.tx() as c:
                event(c, eid, 'hcs.failed', {'attempt': attempt, 'error': type(exc).__name__}, clock())
            counts['failed'] += 1
            continue
        with db.tx() as c:
            _deliver(c, row, result, topic_id, clock)
        counts['sent'] += 1
    return counts


def main():
    from marketplace.db import Database
    from marketplace.onchain.escrow_config import account_from_env
    from marketplace.onchain.hcs import HederaHcsClient, load_topic
    topic_id = load_topic()
    client = HederaHcsClient(topic_id, account_from_env('HEDERA_OPERATOR'))
    try:
        result = mirror_events(Database(), client, lambda: datetime.now(timezone.utc), topic_id)
        print(result)
        if result['failed']:
            raise SystemExit(1)
    finally:
        client.close()


if __name__ == '__main__':
    main()
