"""Spending guardrails. Pure ``evaluate`` plus DB reads (``load``, ``spend_snapshot``).

Everything here is backend-only: caps, spend and reason details are never sent to a model and
never written to an event. Amounts are integer paise. Missing or invalid guardrails fail closed.
"""
from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, ValidationError, model_validator

from marketplace.onboarding import GuardrailsMissing, guardrails_view

IST = ZoneInfo('Asia/Kolkata')

OVER_MONTHLY, OVER_ORDER, OVER_MERCHANT = 'over_monthly_cap', 'over_order_cap', 'over_merchant_cap'
BLOCKED_CATEGORY, NEW_MERCHANT, ABOVE_AUTO = 'blocked_category', 'new_merchant', 'above_auto_approve'
GUARDRAILS_MISSING = 'guardrails_missing'  # fail-closed code, used only when nothing could be loaded
HARD = (OVER_MONTHLY, OVER_ORDER, OVER_MERCHANT, BLOCKED_CATEGORY, GUARDRAILS_MISSING)


class Guardrails(BaseModel):
    monthly_cap_paise: int = Field(gt=0, strict=True)
    per_order_cap_paise: int = Field(gt=0, strict=True)
    per_merchant_cap_paise: int = Field(gt=0, strict=True)
    auto_approve_under_paise: int = Field(default=0, ge=0, strict=True)
    ask_new_merchants: bool = True
    max_negotiation_rounds: int = 4
    max_business_reach_per_day: int = 20
    blocked_categories: list[str] = []

    @model_validator(mode='after')
    def _ordered(self):
        if self.per_order_cap_paise > self.monthly_cap_paise:
            raise ValueError('The per-order cap cannot exceed the monthly cap')
        if self.auto_approve_under_paise > self.per_order_cap_paise:
            raise ValueError('Auto-approve cannot exceed the per-order cap')
        return self


class SpendSnapshot(BaseModel):
    month_spent_paise: int = 0
    merchant_spent_paise: dict[str, int] = {}
    known_merchants: set[str] = set()


class Decision(BaseModel):
    allowed: bool
    needs_human: bool
    reasons: list[str] = []


class GuardrailsRefused(Exception):
    """Raised right before payment when the current guardrails no longer allow it."""

    def __init__(self, reasons: list[str]):
        super().__init__('Payment refused by guardrails')
        self.reasons = list(reasons)


def from_limits(limits: dict) -> Guardrails:
    """Build from the onboarding view. No per-merchant setting exists yet, so it defaults to the monthly cap."""
    try:
        monthly = limits['monthly_cap_paise']
        return Guardrails(monthly_cap_paise=monthly, per_order_cap_paise=limits['per_order_cap_paise'],
                          per_merchant_cap_paise=limits.get('per_merchant_cap_paise') or monthly,
                          **{k: limits[k] for k in ('auto_approve_under_paise', 'ask_new_merchants',
                                                    'max_negotiation_rounds', 'max_business_reach_per_day',
                                                    'blocked_categories') if k in limits})
    except (KeyError, ValidationError) as exc:
        raise GuardrailsMissing('Guardrails are incomplete') from exc


def load(conn, buyer_id: str) -> Guardrails:
    """Current guardrails from onboarding (read fresh each call). Raises GuardrailsMissing."""
    from marketplace.db import loads
    row = conn.one('SELECT taste_profile FROM buyer_agents WHERE buyer_id=?', (buyer_id,))
    if row is None:
        raise GuardrailsMissing('Unknown buyer')
    try:
        return from_limits(guardrails_view(loads(row['taste_profile'])))
    except ValidationError as exc:
        raise GuardrailsMissing('Guardrails are incomplete') from exc


def month_bounds(now: datetime) -> tuple[datetime, datetime]:
    """Start (inclusive) and end (exclusive) of the IST calendar month containing ``now``, in UTC."""
    if now.tzinfo is None:
        raise ValueError('now must be timezone-aware')
    local = now.astimezone(IST)
    start = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = (start.replace(year=start.year + 1, month=1) if start.month == 12
           else start.replace(month=start.month + 1))
    return start.astimezone(timezone.utc), end.astimezone(timezone.utc)


def spend_snapshot(conn, buyer_id: str, now: datetime) -> SpendSnapshot:
    """Succeeded, unrefunded payments. Spend is this IST month; known merchants are all time."""
    start, end = month_bounds(now)
    live = "buyer_id=? AND status='succeeded' AND refunded_at IS NULL"
    month = conn.all(f'SELECT merchant, SUM(amount_paise) AS spent FROM agent_payments WHERE {live} '
                     'AND created_at >= ? AND created_at < ? GROUP BY merchant', (buyer_id, start, end))
    known = conn.all(f'SELECT DISTINCT merchant FROM agent_payments WHERE {live}', (buyer_id,))
    per = {r['merchant']: int(r['spent']) for r in month}
    return SpendSnapshot(month_spent_paise=sum(per.values()), merchant_spent_paise=per,
                         known_merchants={r['merchant'] for r in known})


def cap_reasons(g: Guardrails, s: SpendSnapshot, *, amount_paise: int, merchant: str | None = None) -> list[str]:
    reasons = []
    if s.month_spent_paise + amount_paise > g.monthly_cap_paise:
        reasons.append(OVER_MONTHLY)
    if amount_paise > g.per_order_cap_paise:
        reasons.append(OVER_ORDER)
    if merchant is not None and s.merchant_spent_paise.get(merchant, 0) + amount_paise > g.per_merchant_cap_paise:
        reasons.append(OVER_MERCHANT)
    return reasons


def evaluate(g: Guardrails, s: SpendSnapshot, *, amount_paise: int, merchant: str,
             category: str | None) -> Decision:
    """Pure. Hard reasons refuse; new_merchant / above_auto_approve only need a human."""
    reasons = cap_reasons(g, s, amount_paise=amount_paise, merchant=merchant)
    if category is not None and category.strip().lower() in {c.lower() for c in g.blocked_categories}:
        reasons.append(BLOCKED_CATEGORY)
    if g.ask_new_merchants and merchant not in s.known_merchants:
        reasons.append(NEW_MERCHANT)
    if amount_paise > g.auto_approve_under_paise:
        reasons.append(ABOVE_AUTO)
    allowed = not any(r in HARD for r in reasons)
    return Decision(allowed=allowed, needs_human=allowed and bool({NEW_MERCHANT, ABOVE_AUTO} & set(reasons)),
                    reasons=reasons)


def check(conn, buyer_id: str, *, amount_paise: int, merchant: str, category: str | None,
          now: datetime) -> Decision:
    """Evaluate against the CURRENT guardrails and spend. Missing guardrails refuse."""
    try:
        g = load(conn, buyer_id)
    except GuardrailsMissing:
        return Decision(allowed=False, needs_human=False, reasons=[GUARDRAILS_MISSING])
    return evaluate(g, spend_snapshot(conn, buyer_id, now), amount_paise=amount_paise, merchant=merchant,
                    category=category)


def ensure_payable(db, buyer_id: str, *, amount_paise: int, merchant: str, category: str | None = None,
                   now: datetime, human_approved: bool, conn=None) -> None:
    """I1 calls this immediately before ``wallet.pay``. Re-reads guardrails and spend; raises
    GuardrailsRefused (codes only) on a hard reason.

    ``human_approved`` is ``approval.approved_by != POLICY_APPROVER``. When False (trusted-mode policy
    approval), new_merchant and above_auto_approve also block. I1 must first assert that the approval's
    total and content hash cover this exact amount and merchant: this check trusts that tie.

    Race safety: call it inside the SAME ``db.tx()`` as the settlement hold (pass ``conn=`` or a bound
    db whose ``tx()`` yields that connection). That transaction holds the schema-wide advisory lock, so
    two concurrent payments serialise and the second sees the first's succeeded row. Given ``conn`` it
    never opens a transaction of its own (that would deadlock behind the caller's lock).
    """
    if now.tzinfo is None:
        raise ValueError('now must be timezone-aware')

    def run(c):
        return check(c, buyer_id, amount_paise=amount_paise, merchant=merchant, category=category, now=now)

    if conn is not None:
        decision = run(conn)
    else:
        with db.tx() as c:
            decision = run(c)
    blocking = [r for r in decision.reasons if r in HARD or (not human_approved and r in (NEW_MERCHANT, ABOVE_AUTO))]
    if blocking:
        raise GuardrailsRefused(blocking)
