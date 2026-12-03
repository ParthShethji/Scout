"""Create Scout's HCS audit topic on Hedera testnet (idempotent).

The HEDERA_OPERATOR account pays and is both the submit key (only our backend
can post) and the admin key. The topic ID and HashScan link go to
deployments/hcs.json; rerunning skips creation when that record exists.
Usage: PYTHONPATH=.:agentic_commerce python scripts/hedera/create_hcs_topic.py
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from marketplace.onchain.allowance import _close, _status_name, testnet_client
from marketplace.onchain.escrow_config import HASHSCAN, account_from_env
from marketplace.onchain.hcs import HCS_FILE

MEMO = 'Scout audit log (testnet): hashed deal/approval/onboarding events'


def main() -> int:
    if HCS_FILE.exists() and json.loads(HCS_FILE.read_text()).get('topicId'):
        print(f"HCS topic already exists: {json.loads(HCS_FILE.read_text())['topicId']}")
        return 0
    from hiero_sdk_python import Hbar, PrivateKey, TopicCreateTransaction

    operator = account_from_env('HEDERA_OPERATOR')
    public_key = PrivateKey.from_string_ecdsa(operator.private_key_hex.removeprefix('0x')).public_key()
    client = testnet_client(operator)
    try:
        tx = TopicCreateTransaction(memo=MEMO, admin_key=public_key, submit_key=public_key)
        tx.transaction_fee = Hbar(5)
        receipt = tx.execute(client)
    finally:
        _close(client)
    if _status_name(receipt.status) != 'SUCCESS':
        raise RuntimeError(f'TopicCreate failed: {_status_name(receipt.status)}')
    topic_id = str(receipt.topic_id)
    record = {
        'network': 'testnet', 'topicId': topic_id, 'memo': MEMO,
        'hashscan': f'{HASHSCAN}/topic/{topic_id}',
        'mirror': f'https://testnet.mirrornode.hedera.com/api/v1/topics/{topic_id}/messages',
        'submitKey': 'HEDERA_OPERATOR public key', 'adminKey': 'HEDERA_OPERATOR public key',
        'payer': operator.account_id,
        'createdTransaction': str(receipt.transaction_id) if receipt.transaction_id else None,
        'createdAt': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'messageSchema': 'v1: {v, app, eid, kind, agg, ts, sha256, pub?}; sha256 = SHA-256 of the canonical event row',
    }
    HCS_FILE.write_text(json.dumps(record, indent=2) + '\n')
    print(f"Created {topic_id} {record['hashscan']}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
