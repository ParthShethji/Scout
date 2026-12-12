"""Shared contracts for every Scout lane. Lanes import these and never redefine them.

Real table names: buyers are `buyer_agents` (buyer_id); sellers are `agents` (agent_id).
"""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Literal, Protocol, TypeVar

from pydantic import BaseModel, ConfigDict, Field

T = TypeVar('T', bound=BaseModel)

Tier = Literal['quick', 'ecommerce', 'local']


class _Model(BaseModel):
    model_config = ConfigDict(extra='forbid')


class PlanLine(_Model):
    line_id: str
    phrase: str
    tier: Tier
    quantity: int = Field(ge=1, le=50)
    category: str | None = None
    hard_constraints: dict[str, str] = {}
    preferences: list[str] = []


class TaskPlan(_Model):
    task_id: str
    buyer_id: str
    request_text: str
    lines: list[PlanLine]
    planner: Literal['model', 'template']
    warnings: list[str] = []


class CartItem(_Model):
    provider: str
    product_id: str
    variant_id: str | None
    title: str
    unit_price_paise: int
    quantity: int
    merchant: str
    reason: str | None = None


class Cart(_Model):
    provider: str
    items: list[CartItem]
    subtotal_paise: int
    content_hash: str
    missing: list[str] = []


_PROVIDER_CODES = ('reconnect_required', 'schema_incompatible', 'unavailable')


class ProviderError(Exception):
    code: str

    def __init__(self, code: str, message: str = ''):
        if code not in _PROVIDER_CODES:
            raise ValueError(f'invalid ProviderError code: {code!r}')
        super().__init__(message or code)
        self.code = code


class CartProvider(Protocol):
    name: str

    async def search(self, owner: str, phrase: str, limit: int = 10) -> list[CartItem]: ...
    async def set_items(self, owner: str, items: list[CartItem]) -> Cart: ...
    async def view(self, owner: str) -> Cart: ...


class LLM(Protocol):
    def complete(self, schema: type[T], system: str, data: dict) -> T: ...


class AgentPayment(_Model):
    payment_intent_id: str
    approval_id: str
    merchant: str
    merchant_account_id: str | None
    amount_cents: int
    amount_paise: int
    fee_cents: int
    status: Literal['succeeded', 'declined', 'refunded']
    decline_reason: str | None = None
    # 'usd' on the Connect path (amount_cents = USD cents); 'inr' in ledger mode (amount_cents = INR paise charged).
    currency: Literal['usd', 'inr'] = 'usd'


class AgentWallet(Protocol):
    def pay(self, *, buyer_id: str, approval_id: str, amount_paise: int, merchant: str,
            merchant_account_id: str | None, fee_bps: int, task_id: str | None = None,
            payee: str | None = None, payee_kind: str | None = None, payee_name: str | None = None) -> AgentPayment: ...
    def refund(self, payment: AgentPayment) -> AgentPayment: ...


MeterEvent = Literal['consumer_search', 'consumer_negotiation', 'consumer_alert', 'business_reach', 'deal_closed']


class UsageMeter(Protocol):
    def record(self, *, stripe_customer_id: str, event: MeterEvent, idempotency_key: str, quantity: int = 1) -> None: ...


def paise_to_cents(paise: int, inr_per_usd: Decimal) -> int:
    """INR paise to USD cents (paise / inr_per_usd), rounded half up, minimum 1."""
    cents = (Decimal(paise) / inr_per_usd).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    return max(1, int(cents))


TasteKind = Literal['likes_brand', 'avoids_brand', 'likes_flavour', 'dietary', 'price_sensitivity', 'size']


class TasteSuggestion(_Model):
    category: str
    kind: TasteKind
    value: str
    evidence: str


class TasteProposer(Protocol):
    def __call__(self, *, chat: list[str], signals: list[dict], llm: LLM | None) -> list[TasteSuggestion]: ...


class PaymentSetup(Protocol):
    """Lane S implements it in marketplace/payments/billing.py; Lane A receives it by injection."""

    def ensure_customer(self, buyer_id: str, email: str) -> str: ...  # cus_...
    def create_setup_intent(self, customer_id: str) -> str: ...  # client secret
