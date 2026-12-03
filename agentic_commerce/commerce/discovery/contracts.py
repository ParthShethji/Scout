from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Tier = Literal['quick_commerce', 'ecommerce', 'p2p']
TIERS = ('quick_commerce', 'ecommerce', 'p2p')


def now():
    return datetime.now(timezone.utc)


def identity():
    return str(uuid4())


class Contract(BaseModel):
    model_config = ConfigDict(extra='forbid', validate_assignment=True)


class SourcePolicy(Contract):
    tiers: list[Tier] = Field(default_factory=lambda: list(TIERS), min_length=1)
    providers: list[str] = Field(default_factory=list)
    compare: bool = False

    @model_validator(mode='after')
    def unique(self):
        if len(set(self.tiers)) != len(self.tiers) or len(set(self.providers)) != len(self.providers):
            raise ValueError('Source order cannot contain duplicates')
        return self


class ProductRequest(Contract):
    text: str = Field(min_length=1, max_length=2000)
    category: str | None = None
    quantity: int = Field(default=1, gt=0, le=1000, strict=True)
    pack_size: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)
    pack_unit: Literal['ml', 'l', 'g', 'kg', 'unit'] | None = None
    filters: dict[str, str] = Field(default_factory=dict)
    excluded_brands: list[str] = Field(default_factory=list)
    preferences: list[str] = Field(default_factory=list)
    location: str | None = None
    delivery_deadline: datetime | None = None
    allow_split_quantity: bool = False
    sources: SourcePolicy = Field(default_factory=SourcePolicy)
    unresolved: list[str] = Field(default_factory=list)

    @field_validator('text')
    @classmethod
    def nonempty(cls, value):
        if not value.strip():
            raise ValueError('Product text cannot be empty')
        return value.strip()

    @field_validator('delivery_deadline')
    @classmethod
    def aware(cls, value):
        if value and value.tzinfo is None:
            raise ValueError('Delivery deadline requires a timezone')
        return value

    @model_validator(mode='after')
    def pack(self):
        if (self.pack_size is None) != (self.pack_unit is None):
            raise ValueError('Pack size and unit must be supplied together')
        return self


class LineRequest(ProductRequest):
    # Private: never pass this object to providers, models, or ordinary events.
    budget_paise: int | None = Field(default=None, gt=0, strict=True)

    def public(self):
        return ProductRequest.model_validate(self.model_dump(exclude={'budget_paise'}))


class DiscoveryOffer(Contract):
    snapshot_id: str = Field(default_factory=identity)
    provider_id: str
    connection_id: str | None = None
    tier: Tier
    product_id: str
    variant_id: str | None = None
    seller_id: str | None = None
    title: str
    category: str | None = None
    attributes: dict[str, str] = Field(default_factory=dict)
    pack_size: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)
    pack_unit: str | None = None
    available_quantity: int | None = Field(default=None, ge=0)
    unit_price_paise: int | None = Field(default=None, ge=0, strict=True)
    # A fee belongs to a group, never multiplied by line count.
    group_fee_paise: int | None = Field(default=None, ge=0, strict=True)
    minimum_order_paise: int | None = Field(default=None, ge=0, strict=True)
    currency: Literal['INR'] = 'INR'
    serviceable: bool | None = None
    location: str | None = None
    delivery_by: datetime | None = None
    observed_at: datetime = Field(default_factory=now)
    expires_at: datetime
    handoff_url: str | None = None
    scores: dict[str, float] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)

    @field_validator('observed_at', 'expires_at', 'delivery_by')
    @classmethod
    def aware(cls, value):
        if value and value.tzinfo is None:
            raise ValueError('Offer times require timezones')
        return value


class Assessment(Contract):
    stage: str
    method: str
    outcome: str
    evidence: list[str] = Field(default_factory=list)
    unresolved: list[str] = Field(default_factory=list)
    scores: dict[str, float] = Field(default_factory=dict)
    model_confidence: float | None = None
    elapsed_ms: float = 0


class Candidate(Contract):
    offer: DiscoveryOffer
    eligibility: Literal['qualified', 'provisional', 'rejected']
    checks: dict[str, Literal['pass', 'fail', 'unknown']]
    relevance: float
    missing_features: list[str] = Field(default_factory=list)


class Attempt(Contract):
    provider_id: str
    tier: Tier
    status: str
    calls: int = 0
    elapsed_ms: float = 0


class LineResult(Contract):
    status: Literal['matched', 'provisional', 'no_match', 'incomplete']
    candidates: list[Candidate] = Field(default_factory=list)
    attempts: list[Attempt] = Field(default_factory=list)
    assessments: list[Assessment] = Field(default_factory=list)
    cursor: int = 0
    warnings: list[str] = Field(default_factory=list)
    model_calls: dict[str, int] = Field(default_factory=lambda: {
        'interpretation': 0, 'ambiguity_review': 0, 'validation_rounds': 0, 'classifier_http': 0})
