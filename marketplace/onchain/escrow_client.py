"""Thin web3 client for the official, unmodified AuthCaptureEscrow on Hedera testnet.

Mapping (build-plan §2b): HELD=authorize, RELEASED=capture, REFUNDED=void,
timeout=reclaim (payer, after authorizationExpiry), dispute=refund.
Idempotency: ``salt`` is derived from ``deal_id`` so the escrow rejects a
repeated payment for the same deal (PaymentAlreadyCollected).
"""
from __future__ import annotations

import time
from dataclasses import astuple, dataclass

from eth_utils import keccak, to_checksum_address

from marketplace.onchain.escrow_config import (
    TESTNET_CHAIN_ID,
    TESTNET_RPC_URL,
    USDC_EVM_ADDRESS,
    HederaAccount,
    load_abi,
    load_deployment,
    require_testnet,
)

SALT_DOMAIN = b"scout:w1:deal:"
ZERO = "0x0000000000000000000000000000000000000000"
UINT48_MAX = 2**48 - 1
UINT120_MAX = 2**120 - 1
GAS_MARGIN = 1.4
# eth_estimateGas under-prices HTS system-contract calls (observed INSUFFICIENT_GAS at 150k for an
# authorize that needed more), so token-moving escrow calls use a fixed limit. Hedera bills >= 80%.
HTS_GAS = 1_000_000
ERC20_BALANCE_ABI = [{"type": "function", "name": "balanceOf", "stateMutability": "view",
                      "inputs": [{"name": "a", "type": "address"}], "outputs": [{"name": "", "type": "uint256"}]}]


def deal_salt(deal_id: str) -> int:
    """Deterministic uint256 salt for a deal; same deal -> same payment hash."""
    if not deal_id:
        raise ValueError("deal_id is required")
    return int.from_bytes(keccak(SALT_DOMAIN + deal_id.encode()), "big")


@dataclass(frozen=True)
class PaymentInfo:
    operator: str
    payer: str
    receiver: str
    token: str
    maxAmount: int
    preApprovalExpiry: int
    authorizationExpiry: int
    refundExpiry: int
    minFeeBps: int
    maxFeeBps: int
    feeReceiver: str
    salt: int

    def as_tuple(self) -> tuple:
        values = list(astuple(self))
        for i in (0, 1, 2, 3, 10):
            values[i] = to_checksum_address(values[i])
        return tuple(values)


def build_payment_info(*, operator: str, payer: str, receiver: str, max_amount: int, deal_id: str,
                       now: int | None = None, pre_approval_ttl: int = 3600, authorization_ttl: int = 86400,
                       refund_ttl: int = 7 * 86400, token: str = USDC_EVM_ADDRESS) -> PaymentInfo:
    """PaymentInfo with no fees and expiries relative to ``now``; validated like the contract does."""
    now = int(time.time()) if now is None else int(now)
    if not 0 < max_amount <= UINT120_MAX:
        raise ValueError("max_amount must be a positive uint120")
    pre, auth, refund = now + pre_approval_ttl, now + authorization_ttl, now + refund_ttl
    if not (pre <= auth <= refund <= UINT48_MAX):
        raise ValueError("Expiries must satisfy preApproval <= authorization <= refund")
    return PaymentInfo(operator, payer, receiver, token, max_amount, pre, auth, refund, 0, 0, ZERO,
                       deal_salt(deal_id))


class EscrowClient:
    """Sends escrow transactions signed by the given Hedera ECDSA accounts."""

    def __init__(self, deployment: dict | None = None, rpc_url: str = TESTNET_RPC_URL, w3=None):
        require_testnet()
        from web3 import Web3

        self.deployment = deployment or load_deployment()
        self.w3 = w3 or Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 60}))
        contracts = self.deployment["contracts"]
        self.escrow = self.w3.eth.contract(address=to_checksum_address(contracts["AuthCaptureEscrow"]["evmAddress"]),
                                           abi=load_abi("AuthCaptureEscrow"))
        self.collector = self.w3.eth.contract(
            address=to_checksum_address(contracts["PreApprovalPaymentCollector"]["evmAddress"]),
            abi=load_abi("PreApprovalPaymentCollector"))

    # ---- reads -------------------------------------------------------
    def payment_hash(self, info: PaymentInfo) -> bytes:
        return self.escrow.functions.getHash(info.as_tuple()).call()

    def payment_state(self, info: PaymentInfo) -> dict:
        collected, capturable, refundable = self.escrow.functions.paymentState(self.payment_hash(info)).call()
        return {"hasCollectedPayment": collected, "capturableAmount": capturable, "refundableAmount": refundable}

    def is_pre_approved(self, info: PaymentInfo) -> bool:
        return self.collector.functions.isPreApproved(self.payment_hash(info)).call()

    def chain_timestamp(self) -> int:
        return int(self.w3.eth.get_block("latest")["timestamp"])

    def token_balance(self, token: str, holder: str) -> int:
        """ERC-20 facade balanceOf (HTS tokens expose this at their long-zero address)."""
        erc20 = self.w3.eth.contract(address=to_checksum_address(token), abi=ERC20_BALANCE_ABI)
        return erc20.functions.balanceOf(to_checksum_address(holder)).call()

    def token_store(self, operator: str) -> str:
        return self.escrow.functions.getTokenStore(to_checksum_address(operator)).call()

    # ---- writes ------------------------------------------------------
    def pre_approve(self, payer: HederaAccount, info: PaymentInfo, **kw) -> dict:
        return self._send(payer, self.collector.functions.preApprove(info.as_tuple()), **kw)

    def authorize(self, operator: HederaAccount, info: PaymentInfo, amount: int, **kw) -> dict:
        fn = self.escrow.functions.authorize(info.as_tuple(), amount, self.collector.address, b"")
        return self._send(operator, fn, **{"gas": HTS_GAS, **kw})

    def capture(self, operator: HederaAccount, info: PaymentInfo, amount: int, **kw) -> dict:
        return self._send(operator, self.escrow.functions.capture(info.as_tuple(), amount, 0, ZERO),
                          **{"gas": HTS_GAS, **kw})

    def void(self, operator: HederaAccount, info: PaymentInfo, **kw) -> dict:
        return self._send(operator, self.escrow.functions.void(info.as_tuple()), **{"gas": HTS_GAS, **kw})

    def reclaim(self, payer: HederaAccount, info: PaymentInfo, **kw) -> dict:
        return self._send(payer, self.escrow.functions.reclaim(info.as_tuple()), **{"gas": HTS_GAS, **kw})

    def refund(self, operator: HederaAccount, info: PaymentInfo, amount: int, **kw) -> dict:
        fn = self.escrow.functions.refund(info.as_tuple(), amount, ZERO, b"")
        return self._send(operator, fn, **{"gas": HTS_GAS, **kw})

    def _send(self, account: HederaAccount, fn, gas: int | None = None, wait: bool = True,
              simulate: bool = True) -> dict:
        """Sign and send. Raises ``EscrowRevert`` with the decoded reason on simulation failure.

        ``simulate=False`` skips the eth_call precheck so a failing call is mined (used by the
        live checks to prove a revert happens on-chain, not only in simulation).
        """
        from eth_account import Account

        signer = Account.from_key(account.private_key_hex)
        if simulate:
            try:
                fn.call({"from": signer.address})  # surfaces custom errors without paying gas
            except Exception as exc:  # web3 raises ContractCustomError / ContractLogicError
                raise EscrowRevert(fn.fn_name, decode_error(self.escrow, exc)) from exc
        if gas is None:  # Hedera bills >= 80% of the limit, so estimate rather than over-provision
            gas = min(max(int(fn.estimate_gas({"from": signer.address}) * GAS_MARGIN), 150_000), 3_000_000)
        tx = fn.build_transaction({
            "from": signer.address, "chainId": TESTNET_CHAIN_ID, "gas": gas,
            "gasPrice": self.w3.eth.gas_price, "nonce": self.w3.eth.get_transaction_count(signer.address),
        })
        signed = signer.sign_transaction(tx)
        tx_hash = self.w3.eth.send_raw_transaction(signed.raw_transaction)
        result = {"function": fn.fn_name, "txHash": "0x" + tx_hash.hex().removeprefix("0x")}
        if wait:
            receipt = self.w3.eth.wait_for_transaction_receipt(tx_hash, timeout=120)
            result.update(status=receipt.status, gasUsed=receipt.gasUsed, blockNumber=receipt.blockNumber)
            if receipt.status != 1:
                raise EscrowRevert(fn.fn_name, f"reverted on-chain (tx {result['txHash']})", result["txHash"])
        return result


class EscrowRevert(RuntimeError):
    def __init__(self, function: str, reason: str, tx_hash: str | None = None):
        super().__init__(f"{function} reverted: {reason}")
        self.function = function
        self.reason = reason
        self.tx_hash = tx_hash


def decode_error(contract, exc: Exception) -> str:
    """Best-effort decode of a custom error selector against the contract + collector ABIs."""
    data = getattr(exc, "data", None)
    if isinstance(data, str) and data.startswith("0x") and len(data) >= 10:
        selector = data[:10]
        for abi_name in ("AuthCaptureEscrow", "PreApprovalPaymentCollector"):
            for item in load_abi(abi_name):
                if item.get("type") != "error":
                    continue
                sig = f"{item['name']}({','.join(_abi_type(i) for i in item['inputs'])})"
                if "0x" + keccak(text=sig)[:4].hex() == selector:
                    return f"{item['name']} {data[10:]}" if len(data) > 10 else item["name"]
        return f"unknown error {selector}"
    return str(exc)


def _abi_type(item: dict) -> str:
    if item["type"].startswith("tuple"):
        return "(" + ",".join(_abi_type(c) for c in item["components"]) + ")" + item["type"][5:]
    return item["type"]
