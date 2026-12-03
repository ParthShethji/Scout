"""Pure checks for onboarding steps 3-6: chain observations, delivery refs, guardrails. No network."""
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest

from marketplace.onboarding import (DEMO_ANSWERS, GuardrailsMissing, ProfileInput, apply_step, guardrails_view,
                                    ready_for_payment)
from marketplace.onboarding_chain import (COLLECTOR_ID, ChainUnavailable, MirrorNode, default_identity_verifier,
                                          observe_identity, observe_wallet)
from marketplace.onboarding_delivery import delivery_status, validated_refs

NOW = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)
ACCOUNT, EVM = '0.0.11711200', '0x5271b52089ac671d2120189c7bb30b64e4a301a0'


class FakeMirror:
    """Mirror-node double: responses keyed by path; ``down`` simulates a network failure."""
    def __init__(self, allowance=1_794_120, balance=17_276_472, associated=True, exists=True, down=False):
        self.calls, self.down = [], down
        self.pages = {
            f'/accounts/{ACCOUNT}': {'account': ACCOUNT, 'deleted': False, 'evm_address': EVM} if exists else None,
            f'/accounts/{ACCOUNT}/tokens': {'tokens': [{'token_id': '0.0.429274', 'balance': balance}] if associated else []},
            f'/accounts/{ACCOUNT}/allowances/tokens': {'allowances': [] if allowance is None else [
                {'owner': ACCOUNT, 'spender': COLLECTOR_ID, 'token_id': '0.0.429274', 'amount': allowance,
                 'amount_granted': 4_000_000}]}}

    def get(self, path, params=None):
        self.calls.append((path, params))
        if self.down:
            raise ChainUnavailable('mirror_ConnectError')
        return self.pages.get(path)


def test_wallet_observation_reads_real_allowance_fields():
    mirror = FakeMirror()
    record = observe_wallet(ACCOUNT, mirror, NOW)
    assert record['status'] == 'verified' and record['usdc_allowance_units'] == 1_794_120
    assert record['usdc_associated'] is True and record['usdc_balance_units'] == 17_276_472
    assert record['spender_id'] == COLLECTOR_ID and record['evm_address'] == EVM
    assert ('/accounts/0.0.11711200/allowances/tokens', {'spender.id': COLLECTOR_ID, 'token.id': '0.0.429274'}) in mirror.calls
    assert not any('key' in k for k in record)


@pytest.mark.parametrize('mirror, status, ready_missing', [
    (FakeMirror(down=True), 'unverified', 'wallet.unverified'),
    (FakeMirror(exists=False), 'not_found', 'wallet.not_found'),
    (FakeMirror(allowance=None), 'verified', 'wallet.usdc_allowance_units'),
    (FakeMirror(associated=False, allowance=None), 'verified', 'wallet.usdc_association'),
])
def test_wallet_failures_never_fabricate_values(mirror, status, ready_missing):
    record = observe_wallet(ACCOUNT, mirror, NOW)
    assert record['status'] == status
    if status != 'verified':
        assert record['usdc_allowance_units'] is None and record['usdc_balance_units'] is None
    profile = apply_step(apply_step(ProfileInput().model_dump(), 'guardrails', DEMO_ANSWERS['guardrails'], NOW),
                         'wallet', record, NOW)
    assert ready_for_payment(profile) == (False, [ready_missing])


def test_malformed_mirror_answer_is_unverified():
    mirror = FakeMirror()
    mirror.pages[f'/accounts/{ACCOUNT}/allowances/tokens']['allowances'][0]['amount'] = '-5'
    assert observe_wallet(ACCOUNT, mirror, NOW)['status'] == 'unverified'
    with pytest.raises(ValueError):
        observe_wallet('302e0201', mirror, NOW)


def test_mirror_client_maps_transport_results():
    def handler(request):
        if request.url.path.endswith('/missing'):
            return httpx.Response(404)
        if request.url.path.endswith('/boom'):
            return httpx.Response(503)
        if request.url.path.endswith('/down'):
            raise httpx.ConnectError('offline')
        return httpx.Response(200, json={'ok': request.url.params.get('token.id')})
    mirror = MirrorNode('https://mirror.test/api/v1', transport=httpx.MockTransport(handler))
    assert mirror.get('/accounts/x', {'token.id': '0.0.429274'}) == {'ok': '0.0.429274'}
    assert mirror.get('/missing') is None
    for path in ('/boom', '/down'):
        with pytest.raises(ChainUnavailable):
            mirror.get(path)


def test_identity_verification_is_injectable_and_honest(monkeypatch):
    monkeypatch.delenv('SCOUT_LIVE_HEDERA', raising=False)
    assert default_identity_verifier() is None
    off = observe_identity('205', None, NOW)
    assert (off['status'], off['verified'], off['reasons']) == ('unverified', False, ['live_hedera_disabled'])
    good = SimpleNamespace(status='verified', verified=True, reasons=[], warnings=[], agent_registry='eip155:296:0x8004',
                           agent_wallet='0x0000000000000000000000000000000000000001')
    seen = []
    record = observe_identity('205', lambda agent: seen.append(agent) or good, NOW, wallet_evm=EVM)
    assert seen == [205] and record['verified'] is True and record['verified_at'] == NOW.isoformat()
    assert record['warnings'] == ['on-chain agentWallet differs from the onboarding wallet account']
    rejected = observe_identity('999', lambda a: SimpleNamespace(status='rejected', verified=False,
                                reasons=['agent is not registered'], warnings=[]), NOW)
    assert (rejected['status'], rejected['verified_at']) == ('rejected', None)
    def broken(agent):
        raise RuntimeError('rpc down')
    assert observe_identity('205', broken, NOW)['status'] == 'unverified'
    profile = apply_step(ProfileInput().model_dump(), 'identity', record, NOW)
    assert profile['onboarding']['steps']['identity']['data']['verified'] is True


def test_delivery_refs_must_belong_to_the_connection():
    connections = {'zepto': {'connection_id': 'c1', 'status': 'reviewed',
                             'delivery': {'address_id': 'addr_1', 'label': 'Home', 'city': 'Bengaluru'}},
                   'instamart': {'connection_id': 'c2', 'status': 'disconnected'}}
    stored = validated_refs({'zepto_address_ref': 'addr_1'}, connections)
    assert stored == {'zepto_address_ref': 'addr_1', 'zepto_connection_id': 'c1',
                      'instamart_address_ref': None, 'instamart_connection_id': None}
    with pytest.raises(ValueError) as wrong:
        validated_refs({'zepto_address_ref': 'addr_other'}, connections)
    assert 'addr_other' not in str(wrong.value)
    with pytest.raises(ValueError, match='Connect instamart'):
        validated_refs({'instamart_address_ref': 'x1'}, connections)
    live = delivery_status({'owner_id': 'o', 'linked_at': NOW.isoformat()}, connections, stored)
    assert live['providers']['zepto'] == {'state': 'reviewed', 'connected': True, 'address_selected': True,
                                          'address_ref_current': True}
    assert live['providers']['instamart']['connected'] is False
    assert 'Bengaluru' not in str(live) and 'Home' not in str(live) and "'o'" not in str(live)
    # The owner picks another address in the basket: the stored ref is reported stale.
    connections['zepto']['delivery']['address_id'] = 'addr_2'
    assert delivery_status({'owner_id': 'o'}, connections, stored)['providers']['zepto']['address_ref_current'] is False
    assert delivery_status(None, connections, stored)['state'] == 'not_linked'


def test_guardrails_accessor_is_fail_closed():
    with pytest.raises(GuardrailsMissing):
        guardrails_view(ProfileInput().model_dump())
    profile = apply_step(ProfileInput().model_dump(), 'guardrails', DEMO_ANSWERS['guardrails'], NOW)
    assert guardrails_view(profile) == {'budget_paise': 600000, 'per_item_cap_paise': 300000,
                                        'approval_mode': 'approve_final', 'payment_mode': 'test'}
    profile['onboarding']['steps']['guardrails']['data']['per_item_cap_paise'] = 700000  # tampered row
    with pytest.raises(ValueError):
        guardrails_view(profile)
