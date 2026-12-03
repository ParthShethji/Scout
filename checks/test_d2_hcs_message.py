"""HCS audit message: privacy guard, size limit and tamper-evident hash (offline)."""
import json
import re

import pytest

from marketplace.onchain.hcs import (FORBIDDEN_KEY_WORDS, MAX_MESSAGE_BYTES, PrivacyViolation, _PUBLIC,
                                     assert_safe, build_message, event_digest)

FORBIDDEN = ('address', 'phone', 'upi', 'floor', 'cap', 'budget', 'token')
TX = '0x' + 'ab12' * 16


def row(kind='deal.agreed', payload=None, **kw):
    return {'event_id': kw.get('event_id', '5f0c6a3e-1b2c-4d5e-8f90-123456789abc'), 'aggregate_id': kw.get('agg', 'deal-1'),
            'kind': kind, 'payload': payload if payload is not None else {}, 'created_at': '2026-12-04T10:00:00+00:00'}


SENSITIVE = {
    'delivery_address': '12 MG Road, Bengaluru 560001', 'address': '0xabc', 'phone': '+91 98765 43210',
    'mobile': '9876543210', 'upi_id': 'asha@okicici', 'vpa': 'asha@ybl', 'price_floor': 180000,
    'min_acceptable_price': 175000, 'spending_cap': 600000, 'per_item_cap': 300000, 'budget_paise': 600000,
    'budget_remaining': 120000, 'access_token': 'tok_live_secret', 'oauth_token': 'ya29.x', 'api_key': 'k',
    'raw_text': 'deliver to my flat near the temple', 'user_message': 'call me on 9876543210',
    'notes': 'gate code 1234', 'customer_name': 'Asha', 'email': 'asha@example.com',
    'amount': 205000, 'currency': 'INR', 'status': 'HELD', 'tx_hash': TX, 'capture_tx': TX,
    'transaction_id': '0.0.11711200@1764751234.123456789', 'deal_id': 'deal-1', 'test_mode': True,
}


def test_forbidden_fields_never_reach_the_message():
    for kind in ('deal.agreed', 'settlement.hold', 'approval.granted', 'onboarding.step_saved', 'zepto.cart_viewed'):
        data = build_message(row(kind, SENSITIVE))
        text = data.decode().lower()
        message = json.loads(data)
        for word in FORBIDDEN:
            assert not re.search(rf'(?<![a-z]){word}(?![a-z])', text), (kind, word)  # 'capture_tx' is fine
        for secret in ('mg road', '98765', 'okicici', 'ybl', '180000', '175000', '600000', '120000',
                       'tok_live', 'ya29', 'temple', 'gate code', 'asha', 'example.com'):
            assert secret not in text, (kind, secret)
        assert message['pub'] == {'amount': 205000, 'currency': 'INR', 'status': 'HELD', 'tx_hash': TX,
                                  'capture_tx': TX, 'transaction_id': SENSITIVE['transaction_id'],
                                  'deal_id': 'deal-1', 'test_mode': True}


@pytest.mark.parametrize('field', ['address', 'phone', 'upi', 'floor', 'cap', 'budget', 'token',
                                   'delivery_address', 'seller_floor', 'budget_cap', 'access_token'])
def test_guard_rejects_forbidden_field(field):
    with pytest.raises(PrivacyViolation):
        assert_safe({'v': 1, 'pub': {field: 1}})


@pytest.mark.parametrize('value', ['+919876543210', '98765 43210', 'asha@okaxis', 'a.b@example.com'])
def test_guard_rejects_contact_like_values(value):
    with pytest.raises(PrivacyViolation):
        assert_safe({'v': 1, 'agg': value})


def test_public_allowlist_has_no_forbidden_words():
    for key in _PUBLIC:
        assert not set(key.split('_')) & FORBIDDEN_KEY_WORDS, key


def test_ids_with_contact_details_are_hashed_not_copied():
    data = build_message(row(agg='+91 98765 43210', event_id='asha@okicici'))
    assert b'98765' not in data and b'okicici' not in data
    assert json.loads(data)['agg'].startswith('h:')


def test_hash_commits_to_full_payload_and_is_stable():
    a = row(payload={'amount': 1, 'private': 'x'})
    b = row(payload={'private': 'x', 'amount': 1})
    c = row(payload={'amount': 1, 'private': 'y'})
    assert event_digest(a) == event_digest(b) != event_digest(c)
    assert json.loads(build_message(a))['sha256'] == event_digest(a)
    assert event_digest({**a, 'payload': json.dumps(a['payload'])}) == event_digest(a)


def test_message_fits_one_chunk_even_with_large_payload():
    big = {'amount': 1, 'status': 'HELD', 'items': ['x' * 500] * 50,
           **{f'{p}_tx': TX for p in ('a', 'b', 'c', 'd', 'e', 'f', 'g', 'h', 'i', 'j', 'k', 'l', 'm', 'n')}}
    data = build_message(row('settlement.release', big))
    assert len(data) <= MAX_MESSAGE_BYTES
    assert json.loads(data)['sha256'] == event_digest(row('settlement.release', big))
