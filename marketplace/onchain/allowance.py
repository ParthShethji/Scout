"""Native HTS (HIP-336) USDC allowance: grant / read / revoke.

The allowance is the on-chain total spending cap. Revoke = set it to 0.
Grant/revoke are signed with the *owner's* key (the payer); reads use the
public mirror node. Spender may be an account (0.0.N) or a contract (0.0.N).
"""
from __future__ import annotations

from dataclasses import dataclass

import httpx

from marketplace.onchain.escrow_config import (
    TESTNET_MIRROR_URL,
    USDC_TOKEN_ID,
    HederaAccount,
    require_testnet,
)


MAX_FEE_HBAR = 5


@dataclass(frozen=True)
class AllowanceResult:
    owner: str
    spender: str
    token_id: str
    amount: int
    status: str
    transaction_id: str | None = None


def testnet_client(payer: HederaAccount):
    """Hiero SDK client for testnet with ``payer`` as operator."""
    require_testnet()
    from hiero_sdk_python import AccountId, Client, Network, PrivateKey

    client = Client(Network("testnet"))
    client.set_operator(
        AccountId.from_string(payer.account_id),
        PrivateKey.from_string_ecdsa(payer.private_key_hex.removeprefix("0x")),
    )
    return client


def set_allowance(owner: HederaAccount, spender_id: str, amount_units: int,
                  token_id: str = USDC_TOKEN_ID) -> AllowanceResult:
    """Set the owner's allowance for ``spender_id`` to exactly ``amount_units``."""
    if amount_units < 0:
        raise ValueError("Allowance cannot be negative")
    from hiero_sdk_python import AccountAllowanceApproveTransaction, AccountId, Hbar, TokenId

    client = testnet_client(owner)
    try:
        tx = AccountAllowanceApproveTransaction().approve_token_allowance(
            TokenId.from_string(token_id),
            AccountId.from_string(owner.account_id),
            AccountId.from_string(spender_id),
            amount_units,
        )
        tx.transaction_fee = Hbar(MAX_FEE_HBAR)  # SDK default (1 HBAR) is rejected on testnet
        receipt = tx.execute(client)
        status = _status_name(receipt.status)
        tx_id = str(receipt.transaction_id) if receipt.transaction_id else None
    finally:
        _close(client)
    if status != "SUCCESS":
        raise RuntimeError(f"Allowance update failed: {status}")
    return AllowanceResult(owner.account_id, spender_id, token_id, amount_units, status, tx_id)


def associate_token(account: HederaAccount, token_id: str = USDC_TOKEN_ID) -> str:
    """Explicitly associate ``account`` with the token (needed before granting an allowance).

    Returns the status; TOKEN_ALREADY_ASSOCIATED_TO_ACCOUNT counts as success.
    """
    from hiero_sdk_python import AccountId, Hbar, TokenAssociateTransaction, TokenId

    client = testnet_client(account)
    try:
        tx = TokenAssociateTransaction(AccountId.from_string(account.account_id), [TokenId.from_string(token_id)])
        tx.transaction_fee = Hbar(MAX_FEE_HBAR)
        status = _status_name(tx.execute(client).status)
    finally:
        _close(client)
    if status not in ("SUCCESS", "TOKEN_ALREADY_ASSOCIATED_TO_ACCOUNT"):
        raise RuntimeError(f"Token association failed: {status}")
    return status


def transfer_token(sender: HederaAccount, to_id: str, amount_units: int, token_id: str = USDC_TOKEN_ID) -> str:
    """Native HTS transfer (used to fund the buyer agent from the operator). Returns the tx ID."""
    from hiero_sdk_python import AccountId, Hbar, TokenId, TransferTransaction

    client = testnet_client(sender)
    try:
        token = TokenId.from_string(token_id)
        tx = (TransferTransaction()
              .add_token_transfer(token, AccountId.from_string(sender.account_id), -amount_units)
              .add_token_transfer(token, AccountId.from_string(to_id), amount_units))
        tx.transaction_fee = Hbar(MAX_FEE_HBAR)
        receipt = tx.execute(client)
        status = _status_name(receipt.status)
    finally:
        _close(client)
    if status != "SUCCESS":
        raise RuntimeError(f"Token transfer failed: {status}")
    return str(receipt.transaction_id)


def token_balance(account: str, token_id: str = USDC_TOKEN_ID, mirror_url: str = TESTNET_MIRROR_URL) -> int:
    """Mirror-node token balance (base units) for an account ID or EVM address; 0 if none."""
    response = httpx.get(f"{mirror_url}/accounts/{account}/tokens", params={"token.id": token_id}, timeout=20)
    if response.status_code == 404:
        return 0
    response.raise_for_status()
    rows = response.json().get("tokens", [])
    return int(rows[0]["balance"]) if rows else 0


def revoke_allowance(owner: HederaAccount, spender_id: str, token_id: str = USDC_TOKEN_ID) -> AllowanceResult:
    return set_allowance(owner, spender_id, 0, token_id)


def read_allowance(owner_id: str, spender_id: str, token_id: str = USDC_TOKEN_ID,
                   mirror_url: str = TESTNET_MIRROR_URL, http: httpx.Client | None = None) -> int:
    """Current remaining allowance (base units) according to the mirror node."""
    url = f"{mirror_url}/accounts/{owner_id}/allowances/tokens"
    params = {"spender.id": spender_id, "token.id": token_id}
    client = http or httpx.Client(timeout=20)
    try:
        response = client.get(url, params=params)
        response.raise_for_status()
        rows = response.json().get("allowances", [])
    finally:
        if http is None:
            client.close()
    for row in rows:
        if row.get("spender") == spender_id and row.get("token_id") == token_id:
            return int(row.get("amount", 0))
    return 0


def _status_name(status) -> str:
    try:
        from hiero_sdk_python import ResponseCode

        return ResponseCode(status).name
    except Exception:
        return str(getattr(status, "name", status))


def _close(client) -> None:
    close = getattr(client, "close", None)
    if callable(close):
        close()
