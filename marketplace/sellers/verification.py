"""Seller -> ERC-8004 agent ID -> ``verify_agent`` hook, with an injectable verifier.

* Tests inject a fake verifier (offline).
* ``SCOUT_LIVE_HEDERA=1`` uses ``verify_agent`` against Hedera testnet (read-only eth_calls).
* Otherwise the default is the *recorded* verifier: it trusts the registrations written to
  ``deployments/erc8004-agents.json`` on Day 1 and says so in ``mode``/``warnings``. It never
  claims an on-chain read it did not make.

A seller without an agent ID (or whose verification is not ``verified``) is rejected
before it can quote. RPC errors are not a pass: they reject too (fail closed).
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Callable, Optional

LIVE_ENV = 'SCOUT_LIVE_HEDERA'
DEPLOYMENTS = Path(__file__).resolve().parents[2] / 'deployments' / 'erc8004-agents.json'


@dataclass(frozen=True)
class Verification:
    seller_id: str
    agent_id: Optional[int]
    status: str  # verified | rejected | error
    verified: bool
    mode: str    # live | recorded | fake
    reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    hashscan_url: Optional[str] = None

    def public(self) -> dict:
        return {'seller_id': self.seller_id, 'erc8004_agent_id': self.agent_id, 'status': self.status,
                'verified': self.verified, 'mode': self.mode, 'reasons': list(self.reasons),
                'warnings': list(self.warnings), 'hashscan_url': self.hashscan_url}


Verifier = Callable[['SellerRecord'], Verification]  # noqa: F821 (SellerRecord lives in registry)


@lru_cache(maxsize=1)
def recorded_agents() -> dict:
    try:
        return json.loads(DEPLOYMENTS.read_text()).get('agents', {})
    except (OSError, ValueError):
        return {}


def recorded_verifier(record) -> Verification:
    entry = recorded_agents().get(record.seller_id) or {}
    if record.agent_id is None or entry.get('agent_id') != record.agent_id:
        return Verification(record.seller_id, record.agent_id or record.claimed_agent_id, 'rejected', False, 'recorded',
                            ['agent is not registered in the ERC-8004 Identity Registry (no recorded registration)'])
    return Verification(record.seller_id, record.agent_id, 'verified', True, 'recorded',
                        warnings=['offline: registration read from deployments/erc8004-agents.json, not from chain this run'],
                        hashscan_url=entry.get('owner_hashscan'))


def live_verifier(record) -> Verification:
    agent_id = record.agent_id if record.agent_id is not None else record.claimed_agent_id
    if agent_id is None:
        return Verification(record.seller_id, None, 'rejected', False, 'live', ['seller has no ERC-8004 agent id'])
    from marketplace.onchain.identity import verify_agent
    result = verify_agent(agent_id, record.payout_address)
    return Verification(record.seller_id, agent_id, result.status, result.verified, 'live',
                        list(result.reasons), list(result.warnings), result.hashscan_url)


def default_verifier() -> Verifier:
    return live_verifier if os.environ.get(LIVE_ENV) == '1' else recorded_verifier


def fake_verifier(verified_agent_ids: set[int]) -> Verifier:
    """Offline test double: only the given agent IDs verify."""
    def verify(record) -> Verification:
        agent_id = record.agent_id if record.agent_id is not None else record.claimed_agent_id
        if record.agent_id is not None and record.agent_id in verified_agent_ids:
            return Verification(record.seller_id, agent_id, 'verified', True, 'fake')
        return Verification(record.seller_id, agent_id, 'rejected', False, 'fake',
                            ['agent is not registered in the ERC-8004 Identity Registry'])
    return verify
