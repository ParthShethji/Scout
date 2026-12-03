"""Read-only Hedera checks for onboarding steps 4 (wallet) and 6 (identity).

Nothing here signs or submits a transaction, and no key is ever accepted. Each
result is an observation with an explicit status: a failed or partial read is
``unverified`` with every chain value left as ``None``, never a guessed number.
The mirror client and the ERC-8004 verifier are injectable so tests use fakes.
"""
from __future__ import annotations

import os
import re
from datetime import datetime
from typing import Any, Callable, Optional, Protocol

import httpx

from marketplace.onchain.escrow_config import TESTNET_MIRROR_URL, USDC_TOKEN_ID

# PreApprovalPaymentCollector (deployments/hedera-testnet.json): the escrow pulls USDC through it.
COLLECTOR_ID = '0.0.11711193'
ACCOUNT_ID = re.compile(r'^\d{1,5}\.\d{1,5}\.\d{1,12}$')
EVM = re.compile(r'^0x[0-9a-fA-F]{40}$')


class ChainUnavailable(RuntimeError):
    """The mirror node could not answer; the state is unknown, not negative."""


class Mirror(Protocol):
    def get(self, path: str, params: Optional[dict] = None) -> Optional[dict]: ...


class MirrorNode:
    """Minimal GET client for the public Hedera testnet mirror node. 404 -> ``None``."""

    def __init__(self, base_url: str = TESTNET_MIRROR_URL, *, transport: httpx.BaseTransport | None = None,
                 timeout: float = 10.0):
        self.base_url, self.transport, self.timeout = base_url.rstrip('/'), transport, timeout

    def get(self, path, params=None):
        try:
            with httpx.Client(transport=self.transport, timeout=self.timeout, follow_redirects=False) as client:
                response = client.get(self.base_url + path, params=params)
        except httpx.HTTPError as exc:
            raise ChainUnavailable(f'mirror_{type(exc).__name__}') from None
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise ChainUnavailable(f'mirror_http_{response.status_code}')
        try:
            body = response.json()
        except ValueError:
            raise ChainUnavailable('mirror_bad_json') from None
        if not isinstance(body, dict):
            raise ChainUnavailable('mirror_bad_json')
        return body


def observe_wallet(account_id: str, mirror: Mirror, now: datetime, *, token_id: str = USDC_TOKEN_ID,
                   spender_id: str = COLLECTOR_ID) -> dict:
    """Account existence, USDC association/balance and the USDC allowance to the collector."""
    if not ACCOUNT_ID.match(account_id or ''):
        raise ValueError('Enter a Hedera account ID such as 0.0.12345')
    record = dict(hedera_account_id=account_id, network='testnet', source='mirror_node', token_id=token_id,
                  spender_id=spender_id, observed_at=now.isoformat(), evm_address=None, usdc_associated=None,
                  usdc_balance_units=None, usdc_allowance_units=None, reason=None)
    try:
        account = mirror.get(f'/accounts/{account_id}')
        if account is None or account.get('account') != account_id:
            return record | dict(status='not_found', reason='account_not_found_on_testnet')
        if account.get('deleted') is True:
            return record | dict(status='not_found', reason='account_deleted')
        tokens = mirror.get(f'/accounts/{account_id}/tokens', {'token.id': token_id})
        allowances = mirror.get(f'/accounts/{account_id}/allowances/tokens',
                                {'spender.id': spender_id, 'token.id': token_id})
        if tokens is None or allowances is None:
            raise ChainUnavailable('mirror_missing_relationship')
        held = [t for t in tokens.get('tokens') or [] if t.get('token_id') == token_id]
        granted = [a for a in allowances.get('allowances') or []
                   if a.get('owner') == account_id and a.get('spender') == spender_id and a.get('token_id') == token_id]
        balance = _units(held[0]['balance']) if held else None
        allowance = _units(granted[0]['amount']) if granted else 0
    except (ChainUnavailable, KeyError, TypeError, ValueError, AttributeError) as exc:
        reason = str(exc) if isinstance(exc, ChainUnavailable) else 'mirror_unexpected_response'
        return record | dict(status='unverified', reason=reason)
    evm = account.get('evm_address')
    return record | dict(status='verified', evm_address=evm if isinstance(evm, str) and EVM.match(evm) else None,
                         usdc_associated=bool(held), usdc_balance_units=balance, usdc_allowance_units=allowance)


def _units(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, str)) or not str(value).isdigit():
        raise ValueError('not a token amount')
    return int(value)


Verifier = Callable[[int], Any]


def default_identity_verifier() -> Optional[Verifier]:
    """Live ERC-8004 reads only when SCOUT_LIVE_HEDERA=1; otherwise identity stays unverified."""
    if os.environ.get('SCOUT_LIVE_HEDERA') != '1':
        return None
    from marketplace.onchain.identity import verify_agent
    return verify_agent


def observe_identity(agent_id: str, verifier: Optional[Verifier], now: datetime,
                     wallet_evm: Optional[str] = None) -> dict:
    """Stores the agent ID and the verifier's verdict; ``verified`` only on a verified read."""
    if not re.fullmatch(r'[0-9]{1,78}', agent_id or ''):
        raise ValueError('Enter a numeric ERC-8004 agent ID')
    record = dict(erc8004_agent_id=agent_id, observed_at=now.isoformat(), verified=False, verified_at=None,
                  agent_registry=None, reasons=[], warnings=[])
    if verifier is None:
        return record | dict(status='unverified', reasons=['live_hedera_disabled'])
    try:
        result = verifier(int(agent_id))
        status = {'verified': 'verified', 'rejected': 'rejected'}.get(getattr(result, 'status', None), 'unverified')
        verified = status == 'verified' and getattr(result, 'verified', False) is True
        reasons = [str(r)[:200] for r in list(getattr(result, 'reasons', []) or [])[:5]]
        warnings = [str(w)[:200] for w in list(getattr(result, 'warnings', []) or [])[:5]]
        registry, agent_wallet = getattr(result, 'agent_registry', None), getattr(result, 'agent_wallet', None)
    except Exception:
        return record | dict(status='unverified', reasons=['verifier_failed'])
    if status == 'verified' and not verified:
        status = 'unverified'
    if wallet_evm and isinstance(agent_wallet, str) and agent_wallet.lower() != wallet_evm.lower():
        warnings.append('on-chain agentWallet differs from the onboarding wallet account')
    return record | dict(status=status, verified=verified, verified_at=now.isoformat() if verified else None,
                         agent_registry=registry if isinstance(registry, str) else None,
                         reasons=reasons, warnings=warnings)
