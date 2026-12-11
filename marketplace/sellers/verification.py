"""Seller verification against the marketplace registry (the ``agents`` table).

A seller is verified when its registry row exists and ``status='active'``. Verification is
re-run at discovery, at quote time, at accept and again before a hold, so a seller suspended
mid-deal cannot be paid. Tests and the simulation inject a verifier (``fake_verifier``).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

REGISTRY = 'registry'


@dataclass(frozen=True)
class Verification:
    seller_id: str
    status: str  # verified | rejected
    verified: bool
    mode: str    # registry | fake
    reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def public(self) -> dict:
        return {'seller_id': self.seller_id, 'status': self.status, 'verified': self.verified,
                'mode': self.mode, 'reasons': list(self.reasons), 'warnings': list(self.warnings)}


Verifier = Callable[['SellerRecord'], Verification]  # noqa: F821 (SellerRecord lives in registry)


def registry_verifier(c, record) -> Verification:
    """Verify ``record`` against the agents table using the open transaction ``c``."""
    row = c.one('SELECT status FROM agents WHERE agent_id=?', (record.seller_id,))
    if row is None:
        return Verification(record.seller_id, 'rejected', False, REGISTRY, ['seller is not in the agent registry'])
    if row['status'] != 'active':
        return Verification(record.seller_id, 'rejected', False, REGISTRY,
                            [f'seller agent status is {row["status"]!r}, not active'])
    return Verification(record.seller_id, 'verified', True, REGISTRY)


def fake_verifier(verified_seller_ids: set[str]) -> Verifier:
    """Offline test double: only the given seller IDs verify."""
    def verify(record) -> Verification:
        if record.seller_id in verified_seller_ids:
            return Verification(record.seller_id, 'verified', True, 'fake')
        return Verification(record.seller_id, 'rejected', False, 'fake', ['seller is not in the agent registry'])
    return verify
