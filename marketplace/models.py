from __future__ import annotations
from datetime import datetime, timezone
from typing import Literal, Optional
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Rail = Literal['razorpay', 'crypto']

class StrictModel(BaseModel):
    model_config = ConfigDict(extra='forbid')

class Limits(StrictModel):
    max_amount: int = Field(gt=0, strict=True)
    allowed_rails: list[Rail] = Field(min_length=1)
    expires_at: datetime
    currency: Literal['INR'] = 'INR'
    approval_threshold: int = Field(default=5000000, gt=0, strict=True)

    @field_validator('expires_at')
    @classmethod
    def aware(cls, value):
        if value.tzinfo is None:
            raise ValueError('expires_at must have a timezone')
        return value.astimezone(timezone.utc)

    def check(self, now: datetime, amount: Optional[int] = None, rail: Optional[str] = None):
        if now >= self.expires_at:
            raise ValueError('Limits have expired')
        if amount is not None and (amount <= 0 or amount > self.max_amount):
            raise ValueError('Offer is outside permitted limits')
        if rail is not None and rail not in self.allowed_rails:
            raise ValueError('Rail is not permitted')

class NeedInput(StrictModel):
    buyer_id: str = 'buyer-demo'
    text: str = Field(min_length=3, max_length=2000)
    city: Literal['Mumbai', 'Bengaluru', 'Delhi'] = 'Mumbai'
    category_path: Optional[str] = Field(default=None, pattern=r'^[a-z_]+\.[a-z_]+\.[a-z_]+$')
    attributes: dict[str, str] = Field(default_factory=dict)
    hard_attributes: dict[str, str] = Field(default_factory=dict)
    local_only: bool = False
    search_target: Optional[int] = Field(default=None, gt=0, strict=True)
    limits: Limits

    @model_validator(mode='after')
    def target_within_cap(self):
        if self.search_target and self.search_target > self.limits.max_amount:
            raise ValueError('Search target exceeds hard spending limit')
        return self

class ParsedNeed(StrictModel):
    category_path: str = Field(pattern=r'^[a-z_]+\.[a-z_]+\.[a-z_]+$')
    attributes: dict[str, str] = Field(default_factory=dict)
    city: str

class ProfileInput(StrictModel):
    name: str = Field(default='Demo buyer', min_length=1, max_length=80)
    preferences: dict[str, str] = Field(default_factory=dict)
    weights: dict[str, float] = Field(default_factory=lambda: {'semantic': .35, 'price_fit': .25, 'reputation': .15, 'preference_match': .15, 'responsiveness': .10})

    @field_validator('weights')
    @classmethod
    def valid_weights(cls, value):
        if set(value) != {'semantic','price_fit','reputation','preference_match','responsiveness'}:
            raise ValueError('Supply all five soft preference weights')
        if any(not 0 <= w <= 1 for w in value.values()) or sum(value.values()) <= 0:
            raise ValueError('Weights must be finite, nonnegative, with positive total')
        return {k: v / sum(value.values()) for k, v in value.items()}

class Offer(StrictModel):
    price: int = Field(gt=0, strict=True)
    rail: Rail
    currency: Literal['INR'] = 'INR'
    terms: str = Field(default='Delivery included. Buyer confirmation required.', max_length=500)
    delivery_days: int = Field(default=2, ge=1, le=30)
    valid_until: datetime

    @field_validator('valid_until')
    @classmethod
    def aware(cls, value):
        if value.tzinfo is None:
            raise ValueError('valid_until must have a timezone')
        return value.astimezone(timezone.utc)

class MessageProposal(StrictModel):
    text: str = Field(max_length=1000)
    offer: Offer
    accept: bool = False  # the buyer takes the seller's current ask (offer == that ask); the market closes the deal

class QuoteInput(StrictModel):
    listing_id: str
    offer: Offer

class RFQInput(StrictModel):
    discovery_id: Optional[str] = None
    deadline_seconds: int = Field(default=15, ge=1, le=3600)
    min_quotes: int = Field(default=3, ge=1, le=30)
    seed: int = 42

class Confirmation(StrictModel):
    human_approved: bool = False

class Resolution(StrictModel):
    action: Literal['release', 'refund']

class PublicListing(StrictModel):
    listing_id: str
    agent_id: str
    owner_id: str
    title: str
    category: str
    attributes: dict[str, str]
    city: str
    price: int
    stock: int = Field(ge=0)
    accepted_rails: list[Rail]
    is_new: bool
    score: float
    features: dict[str, float]
    contributions: dict[str, float]
    affordability: Literal['asking_price', 'quote_required', 'eligible_quote']
    quote_price: Optional[int] = None
