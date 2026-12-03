"""Opt-in, read-only live checks of the demo buyer agent's wallet and ERC-8004 identity.

  SCOUT_LIVE_HEDERA=1 pytest checks/test_d3_onboarding_live.py

Only mirror-node GETs and JSON-RPC eth_calls; no transaction is signed or sent.
"""
import os
from datetime import datetime, timezone

import pytest

from marketplace.onboarding import DEMO_ANSWERS, DEMO_IDENTITY, DEMO_WALLET, ProfileInput, apply_step, ready_for_payment
from marketplace.onboarding_chain import COLLECTOR_ID, MirrorNode, default_identity_verifier, observe_identity, observe_wallet

pytestmark = pytest.mark.skipif(os.environ.get('SCOUT_LIVE_HEDERA') != '1',
                                reason='live Hedera testnet checks are opt-in (SCOUT_LIVE_HEDERA=1)')


def test_demo_buyer_agent_is_ready_on_testnet():
    now = datetime.now(timezone.utc)
    wallet = observe_wallet(DEMO_WALLET['hedera_account_id'], MirrorNode(), now)
    print('wallet', {k: wallet[k] for k in ('status', 'usdc_associated', 'usdc_balance_units', 'usdc_allowance_units')})
    assert wallet['status'] == 'verified' and wallet['spender_id'] == COLLECTOR_ID
    assert wallet['usdc_associated'] is True and wallet['usdc_allowance_units'] > 0
    identity = observe_identity(DEMO_IDENTITY['erc8004_agent_id'], default_identity_verifier(), now, wallet['evm_address'])
    print('identity', {k: identity[k] for k in ('status', 'verified', 'reasons', 'warnings')})
    assert identity['status'] == 'verified' and identity['verified'] is True
    profile = ProfileInput().model_dump()
    for step, data in (('guardrails', DEMO_ANSWERS['guardrails']), ('wallet', wallet), ('identity', identity)):
        profile = apply_step(profile, step, data, now)
    assert ready_for_payment(profile) == (True, [])
