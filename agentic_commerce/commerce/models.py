from typing import Literal, Any
from pydantic import BaseModel, ConfigDict, Field, model_validator


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    @model_validator(mode="before")
    @classmethod
    def legacy_names(cls, value):
        if not isinstance(value, dict): return value
        value = dict(value)
        for old, new in (("constraints", "filters"), ("raw_constraints", "raw_filters"),
                         ("tev_relevance", "classifier_relevance"), ("constraints_ok", "filters_ok")):
            if new in cls.model_fields and old in value:
                if new in value and value[new] != value[old]:
                    raise ValueError(f"Conflicting {old} and {new}")
                value[new] = value.pop(old)
        return value


class Filters(Model):
    min_price: float | None = Field(default=None, ge=0)
    max_price: float | None = Field(default=None, ge=0)
    brand: str | None = None
    model: str | None = None
    product_family: str | None = None
    condition: Literal["new", "refurbished", "used"] | None = None
    color: str | None = None
    excluded_brands: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def legacy_market(cls, value):
        if not isinstance(value, dict): return value
        value = dict(value)
        for key, expected in (("region", "IN"), ("currency", "INR")):
            legacy = value.pop(key, None)
            if legacy is not None and str(legacy).upper() != expected:
                raise ValueError(f"Only {expected} is supported; {key} is service configuration")
        return value

    @property
    def region(self): return "IN"

    @property
    def currency(self): return "INR"

    @model_validator(mode="after")
    def consistent(self):
        if self.min_price is not None and self.max_price is not None and self.min_price > self.max_price:
            raise ValueError("min_price exceeds max_price")
        if self.brand and self.brand.casefold() in [s.casefold() for s in self.excluded_brands]:
            raise ValueError("requested brand is excluded")
        return self


# Import compatibility; legacy names are accepted on input, never emitted.
Constraints = Filters


class Intent(Model):
    intent_type: Literal["product_search", "other"] = "product_search"
    raw_category: str | None = None
    raw_subcategory: str | None = None
    raw_attributes: list[str] = Field(default_factory=list, max_length=12)
    raw_filters: Filters = Field(default_factory=Filters)
    confidence: float = Field(default=0, ge=0, le=1)
    unresolved: list[str] = Field(default_factory=list)

    @property
    def raw_constraints(self): return self.raw_filters


class Request(Model):
    user_id: str = "user_demo"
    query: str = Field(min_length=1, max_length=1500)
    filters: Filters = Field(default_factory=Filters)
    category_id: str | None = None
    required_attributes: list[str] = Field(default_factory=list, max_length=12)
    top_k: int = Field(default=5, ge=1, le=10)

    @property
    def constraints(self): return self.filters


class Preference(Model):
    attribute: str
    weight: float
    evidence: list[str]


class UserContext(Model):
    user_id: str
    default_region: str | None = None
    categories: list[str] = Field(default_factory=list)
    preferences: list[Preference] = Field(default_factory=list)
    similar_searches: list[dict] = Field(default_factory=list)
    similar_purchases: list[dict] = Field(default_factory=list)
    typical_price: float | None = None


class Seed(Model):
    category: str | None = None
    subcategory: str | None = None
    search_text: str = ""
    attributes: list[str]
    preferred_attributes: list[str]
    filters: Filters = Field(default_factory=Filters)
    provenance: dict[str, Any]
    embedding: list[float] = Field(default_factory=list)
    allow_attribute_mismatch: bool = False

    @property
    def constraints(self): return self.filters


class Candidate(Model):
    product_id: str
    title: str
    description: str
    category: str
    subcategory: str
    attributes: list[str]
    brand: str
    model: str
    condition: str
    color: str
    currency: str
    price: float = Field(ge=0)
    stock: int = Field(ge=0)
    agent_id: str
    agent_name: str
    vendor_id: str
    region: str
    reputation: float
    policies: list[str]
    retrieval_score: float = 0
    semantic_fit: float = 0
    context_fit: float = 0
    confidence: float | None = Field(default=None, ge=0, le=1)
    confidence_label: str | None = None
    missing_attributes: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    score_components: dict[str, float | None] = Field(default_factory=dict)


class GateA(Model):
    passed: bool
    issues: list[str] = Field(default_factory=list)
    field_scores: dict[str, float] = Field(default_factory=dict)


class ResultCheck(Model):
    product_id: str
    agent_id: str
    category_ok: bool
    attributes_ok: bool
    filters_ok: bool
    semantic_fit: float
    user_context_fit: float | None
    classifier_relevance: float | None
    accepted: bool

    @property
    def tev_relevance(self): return self.classifier_relevance

    @property
    def constraints_ok(self): return self.filters_ok


class GateB(Model):
    passed: bool
    checks: list[ResultCheck]
    centroid_similarity: float | None = None
    centroid_drift: float | None = None
    discrimination: float | None = None
    warnings: list[str] = Field(default_factory=list)


class Outcome(Model):
    status: Literal["ready", "low_confidence", "needs_clarification", "no_match", "validation_failed"]
    user_agent_id: str
    mode: str
    message: str
    intent: Intent | None = None
    seed: Seed | None = None
    context: UserContext | None = None
    results: list[Candidate] = Field(default_factory=list)
    trace: list[dict] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    log_path: str | None = None


class Clarification(ValueError):
    pass
