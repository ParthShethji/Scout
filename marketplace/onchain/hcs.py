"""Hedera Consensus Service audit messages: privacy-safe builder and testnet client.

A message carries only the event kind, IDs, timestamp, allowlisted public fields
(amounts, currency, status, tx hashes) and a SHA-256 of the full event row, so
the log is tamper-evident without leaking content. Testnet only; keys are never
printed.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path

from marketplace.onchain.escrow_config import (
    HASHSCAN, ROOT, TESTNET_MIRROR_URL, ConfigError, HederaAccount, require_testnet)

HCS_FILE = ROOT / 'deployments' / 'hcs.json'
MAX_MESSAGE_BYTES = 1024  # one HCS chunk
SCHEMA_VERSION = 1

_ID = re.compile(r'^[A-Za-z0-9_.:\-]{1,80}$')
_KIND = re.compile(r'^[a-z0-9_]+(\.[a-z0-9_]+)*$')
_WORD = re.compile(r'^[A-Za-z_]{1,32}$')
_TX = re.compile(r'^(0x[0-9a-fA-F]{64}|\d+\.\d+\.\d+@\d+\.\d+)$')
_HASH = re.compile(r'^(sha256:)?[0-9a-f]{64}$')

# Public fields that may be copied verbatim (key -> validator).
_PUBLIC = {
    'amount': lambda v: isinstance(v, int) and not isinstance(v, bool) and 0 <= v < 10**15,
    'currency': lambda v: isinstance(v, str) and re.fullmatch(r'[A-Z]{3,5}', v),
    'status': lambda v: isinstance(v, str) and _WORD.match(v), 'state': lambda v: isinstance(v, str) and _WORD.match(v),
    'operation': lambda v: isinstance(v, str) and _WORD.match(v), 'rail': lambda v: isinstance(v, str) and _WORD.match(v),
    'adapter': lambda v: isinstance(v, str) and _WORD.match(v), 'step': lambda v: isinstance(v, str) and _WORD.match(v),
    'action': lambda v: isinstance(v, str) and _WORD.match(v), 'mode': lambda v: isinstance(v, str) and _WORD.match(v),
    'test_mode': lambda v: isinstance(v, bool), 'acceptable': lambda v: isinstance(v, (bool, int)),
    'network': lambda v: isinstance(v, str) and re.fullmatch(r'[a-z0-9\-:]{1,32}', v),
    'usdc_units': lambda v: isinstance(v, int) and not isinstance(v, bool) and 0 <= v < 10**15,
    'turn': lambda v: isinstance(v, int), 'count': lambda v: isinstance(v, int),
    'deal_id': lambda v: isinstance(v, str) and _ID.match(v), 'listing_id': lambda v: isinstance(v, str) and _ID.match(v),
    'agent_id': lambda v: isinstance(v, (str, int)) and _ID.match(str(v)),
    'quote_id': lambda v: isinstance(v, str) and _ID.match(v), 'approval_id': lambda v: isinstance(v, str) and _ID.match(v),
    'payment_id': lambda v: isinstance(v, str) and _ID.match(v),
    'content_hash': lambda v: isinstance(v, str) and _HASH.match(v), 'cart_hash': lambda v: isinstance(v, str) and _HASH.match(v),
    'tx_hash': lambda v: isinstance(v, str) and _TX.match(v), 'transaction_id': lambda v: isinstance(v, str) and _TX.match(v),
}
# Any key containing one of these words is refused outright (checked on '_'-separated parts).
FORBIDDEN_KEY_WORDS = frozenset({
    'address', 'addr', 'phone', 'mobile', 'upi', 'vpa', 'floor', 'min', 'cap', 'caps', 'budget', 'limit',
    'token', 'tokens', 'key', 'secret', 'password', 'otp', 'text', 'message', 'note', 'notes', 'email',
    'name', 'city', 'pincode', 'location', 'query', 'request', 'answers'})
_PHONE = re.compile(r'(?<![\w@.:\-+])(\+\d{1,3}[\- ]?)?[6-9]\d{4}[\- ]?\d{5}(?!\w)|\+\d{10,14}(?!\w)')
_UPI_OR_EMAIL = re.compile(r'[\w.\-]+@[A-Za-z][A-Za-z.]+')


class PrivacyViolation(ValueError):
    pass


def event_digest(row: dict) -> str:
    """SHA-256 over the canonical full event row (the tamper-evidence commitment)."""
    payload = row['payload']
    payload = json.loads(payload) if isinstance(payload, str) else payload
    canonical = json.dumps({'event_id': row['event_id'], 'aggregate_id': row['aggregate_id'], 'kind': row['kind'],
                            'payload': payload, 'created_at': row['created_at']},
                           separators=(',', ':'), sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _safe_id(value) -> str:
    value = str(value)
    return value if _ID.match(value) else 'h:' + hashlib.sha256(value.encode()).hexdigest()[:32]


def _public_fields(payload) -> dict:
    out = {}
    if not isinstance(payload, dict):
        return out
    for key, check in _PUBLIC.items():
        if key in payload and payload[key] is not None and check(payload[key]):
            out[key] = payload[key]
    for key, value in payload.items():  # tx hashes under names like capture_tx / void_tx_hash
        if key not in out and (key.endswith('_tx') or key.endswith('_tx_hash')) and isinstance(value, str) \
                and _TX.match(value) and not _forbidden_key(key):
            out[key] = value
    return out


def _forbidden_key(key: str) -> bool:
    return any(part in FORBIDDEN_KEY_WORDS for part in re.split(r'[_\-.]', key.lower()))


def assert_safe(message: dict) -> None:
    """Final guard: refuse forbidden keys anywhere and phone/UPI/email-looking values."""
    def walk(node):
        if isinstance(node, dict):
            for k, v in node.items():
                if _forbidden_key(str(k)):
                    raise PrivacyViolation(f'forbidden field in HCS message: {k}')
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
        elif isinstance(node, str) and (_PHONE.search(node) or _UPI_OR_EMAIL.search(node)):
            raise PrivacyViolation('value looks like contact or payment detail')
    walk(message)


def build_message(row: dict) -> bytes:
    """Compact JSON for one event; always <= MAX_MESSAGE_BYTES and privacy-checked."""
    payload = row['payload']
    payload = json.loads(payload) if isinstance(payload, str) else payload
    kind = row['kind'] if _KIND.match(row['kind'] or '') and len(row['kind']) <= 64 else 'unknown'
    message = {'v': SCHEMA_VERSION, 'app': 'scout', 'eid': _safe_id(row['event_id']), 'kind': kind,
               'agg': _safe_id(row['aggregate_id']), 'ts': str(row['created_at'])[:40],
               'sha256': event_digest(row)}
    public = _public_fields(payload)
    if public:
        message['pub'] = public
    assert_safe(message)
    data = json.dumps(message, separators=(',', ':'), sort_keys=True).encode()
    if len(data) > MAX_MESSAGE_BYTES:  # drop optional fields; the hash still commits to everything
        message.pop('pub', None)
        data = json.dumps(message, separators=(',', ':'), sort_keys=True).encode()
    return data


@dataclass(frozen=True)
class SubmitResult:
    sequence_number: int
    transaction_id: str | None
    consensus_timestamp: str | None


def message_link(topic_id: str, consensus_timestamp: str | None) -> str:
    if consensus_timestamp:
        return f'{HASHSCAN}/transaction/{consensus_timestamp}'
    return f'{HASHSCAN}/topic/{topic_id}'


def load_topic(path: Path = HCS_FILE) -> str:
    if not path.exists():
        raise ConfigError('No HCS topic yet; run scripts/hedera/create_hcs_topic.py')
    record = json.loads(path.read_text())
    if record.get('network') != 'testnet' or not record.get('topicId'):
        raise ConfigError('deployments/hcs.json is not a testnet topic record')
    return record['topicId']


class HederaHcsClient:
    """Submits messages as the HEDERA_OPERATOR (the topic's submit key). Testnet only."""

    def __init__(self, topic_id: str, operator: HederaAccount, mirror_url: str = TESTNET_MIRROR_URL,
                 http=None, max_fee_hbar: int = 2):
        require_testnet()
        if 'testnet' not in mirror_url:
            raise ConfigError('mirror node must be testnet')
        import httpx
        from marketplace.onchain.allowance import testnet_client
        self.topic_id, self.mirror_url, self.max_fee_hbar = topic_id, mirror_url.rstrip('/'), max_fee_hbar
        self.http = http or httpx.Client(timeout=15)
        self._client = testnet_client(operator)

    def close(self):
        from marketplace.onchain.allowance import _close
        _close(self._client)

    def submit(self, message: bytes) -> SubmitResult:
        if len(message) > MAX_MESSAGE_BYTES:
            raise ValueError('HCS message exceeds one chunk')
        from hiero_sdk_python import Hbar, TopicId, TopicMessageSubmitTransaction
        from marketplace.onchain.allowance import _status_name
        tx = TopicMessageSubmitTransaction(topic_id=TopicId.from_string(self.topic_id), message=message)
        tx.transaction_fee = Hbar(self.max_fee_hbar)
        receipt = tx.execute(self._client)
        status = _status_name(receipt.status)
        if status != 'SUCCESS':
            raise RuntimeError(f'TopicMessageSubmit failed: {status}')
        sequence = int(receipt.topic_sequence_number)
        return SubmitResult(sequence, str(receipt.transaction_id) if receipt.transaction_id else None,
                            self.consensus_timestamp(sequence))

    def consensus_timestamp(self, sequence: int, attempts: int = 6, delay: float = 2.0) -> str | None:
        for _ in range(attempts):  # mirror node usually lags consensus by a few seconds
            response = self.http.get(f'{self.mirror_url}/topics/{self.topic_id}/messages/{sequence}')
            if response.status_code == 200:
                return response.json().get('consensus_timestamp')
            time.sleep(delay)
        return None

    def find(self, event_id: str, pages: int = 5) -> SubmitResult | None:
        """Look for an already-posted message for ``event_id`` (crash recovery, no double post)."""
        url = f'{self.mirror_url}/topics/{self.topic_id}/messages?limit=100&order=desc'
        for _ in range(pages):
            response = self.http.get(url)
            response.raise_for_status()
            body = response.json()
            for item in body.get('messages', []):
                try:
                    decoded = json.loads(base64.b64decode(item['message']))
                except (ValueError, KeyError):
                    continue
                if isinstance(decoded, dict) and decoded.get('eid') == event_id:
                    return SubmitResult(int(item['sequence_number']), None, item.get('consensus_timestamp'))
            nxt = (body.get('links') or {}).get('next')
            if not nxt:
                return None
            url = self.mirror_url.removesuffix('/api/v1') + nxt
        return None
