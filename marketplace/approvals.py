"""Approval gate (build plan section 1b): human-approved agent payments.

Approvals are bound to a caller-computed content hash (e.g. zepto_cart.cart_hash)
and an exact total in paise, expire after APPROVAL_TTL or on any content change,
and are single use. State lives only in the append-only ``events`` table:

  approval.requested  aggregate=request_id   components, mode, payment mode, status
  approval.approved   aggregate=request_id   who approved ('policy' for trusted mode)
  approval.rejected   aggregate=request_id
  approval.granted    aggregate=approval_id  one per component of an approved request
  approval.consumed   aggregate=approval_id  an order or escrow hold used it
  approval.expired    aggregate=request_id|approval_id  reason ttl|content_changed|superseded|payment_failed

Payloads carry ids, scope, content hash, totals, mode and status only. Budget and
per-item cap come from onboarding guardrails, are read inside the transaction and
are never written to events.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Callable, Optional, Protocol
from uuid import uuid4

from marketplace.db import event, loads

APPROVAL_TTL = timedelta(minutes=10)
MODES = ('approve_each', 'approve_final', 'trusted_within_limits')
DEFAULT_MODE = 'approve_final'
PAYMENT_MODES = ('test', 'real')
PAYMENT_SCOPES = frozenset({'cake_deal', 'zepto_cart'})
POLICY_APPROVER = 'policy'
_SCOPE = re.compile(r'^[a-z0-9_:.\-]{1,64}$')
_HASH = re.compile(r'^(sha256:)?[0-9a-f]{64}$')
_ID = re.compile(r'^[A-Za-z0-9_.:\-]{1,80}$')
# Summary keys that would leak private guardrails, floors or contact/payment details.
_PRIVATE_WORDS = frozenset({'budget', 'cap', 'caps', 'limit', 'floor', 'min', 'address', 'addr', 'phone',
                            'mobile', 'upi', 'vpa', 'token', 'key', 'secret', 'password', 'otp', 'email', 'pin',
                            'pincode'})
_CONTACT = re.compile(r'[\w.\-]+@[A-Za-z][A-Za-z.]+|(?<!\d)(\+91[\- ]?)?[6-9]\d{9}(?!\d)')
MAX_SUMMARY_CHARS = 8000


class ApprovalError(Exception):
    code = 'approval_error'

    def __init__(self, detail: Optional[str] = None):
        super().__init__(detail or self.code)


class ApprovalRequired(ApprovalError): code = 'approval_required'
class ApprovalMismatch(ApprovalError): code = 'approval_mismatch'
class ApprovalExpired(ApprovalError): code = 'approval_expired'
class ApprovalConsumed(ApprovalError): code = 'approval_consumed'


class ApprovalNotPending(ApprovalError):
    """approve/reject on a request that was already decided."""
    code = 'approval_not_pending'


class PaymentModeRefused(ApprovalError):
    """Real mode requested without the explicit per-run toggle (or inside CI)."""
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class Approval:
    approval_id: str
    party_id: str
    scope: str
    content_hash: str
    total_paise: int
    mode: str
    approved_at: datetime
    expires_at: datetime
    # Additive fields (defaults keep the shared contract's constructor valid).
    request_id: Optional[str] = None
    approved_by: str = 'human'
    payment_mode: str = 'test'
    run_id: Optional[str] = None

    @classmethod
    def from_payload(cls, p: dict) -> 'Approval':
        return cls(p['approval_id'], p['party_id'], p['scope'], p['content_hash'], p['total_paise'], p['mode'],
                   datetime.fromisoformat(p['approved_at']), datetime.fromisoformat(p['expires_at']),
                   p.get('request_id'), p.get('approved_by', 'human'), p.get('payment_mode', 'test'), p.get('run_id'))

    def view(self) -> dict:
        return {**asdict(self), 'approved_at': self.approved_at.isoformat(), 'expires_at': self.expires_at.isoformat()}


class ApprovalGate(Protocol):
    def require(self, *, party_id: str, scope: str, content_hash: str, total_paise: int,
                now: datetime) -> Approval: ...

    def consume(self, approval_id: str, *, now: datetime) -> None: ...


def asks(mode: str) -> dict:
    """What the agent must ask a human for in this mode (trusted escalates over limits)."""
    if mode not in MODES:
        raise ValueError(f'Unknown approval mode: {mode}')
    return {'per_selection': mode == 'approve_each', 'before_payment': mode != 'trusted_within_limits'}


def _private_key(key) -> bool:
    return any(part in _PRIVATE_WORDS for part in re.split(r'[_\-.\s]', str(key).lower()))


def check_summary(summary) -> dict:
    """Display summary for the approval card; refused if it carries private or contact data."""
    summary = {} if summary is None else summary
    if not isinstance(summary, dict) or len(str(summary)) > MAX_SUMMARY_CHARS:
        raise ValueError('Summary must be a small object')

    def walk(node):
        if isinstance(node, dict):
            for k, v in node.items():
                if _private_key(k):
                    raise ValueError(f'Summary field is private: {k}')
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
        elif isinstance(node, str) and _CONTACT.search(node):
            raise ValueError('Summary value looks like contact or payment detail')
    walk(summary)
    return summary


def check_component(c: dict) -> dict:
    if not isinstance(c, dict) or not _SCOPE.match(str(c.get('scope', ''))):
        raise ValueError('Component scope must match [a-z0-9_:.-]{1,64}')
    if not isinstance(c.get('content_hash'), str) or not _HASH.match(c['content_hash']):
        raise ValueError('content_hash must be a hex SHA-256')
    total = c.get('total_paise')
    if not isinstance(total, int) or isinstance(total, bool) or total < 0:
        raise ValueError('total_paise must be a non-negative integer')
    return {'scope': c['scope'], 'content_hash': c['content_hash'], 'total_paise': total,
            'summary': check_summary(c.get('summary'))}


def party_buyer(conn, party_id: str) -> str:
    plan = conn.one("SELECT payload FROM events WHERE aggregate_id=? AND kind='party.private' "
                    'ORDER BY created_at DESC LIMIT 1', (party_id,))
    if plan is not None:  # a planned party: limits belong to the buyer who planned it
        return loads(plan['payload'])['plan']['buyer_id']
    return party_id


def onboarding_guardrails(conn, party_id: str) -> Optional[dict]:
    """Default guardrails source: the party's completed onboarding step (read only)."""
    from marketplace.onboarding import step_data
    buyer_id = party_buyer(conn, party_id)
    row = conn.one('SELECT taste_profile FROM buyer_agents WHERE buyer_id=?', (buyer_id,))
    return step_data(loads(row['taste_profile']), 'guardrails') if row else None


class ApprovalService:
    """DB-backed ApprovalGate. ``guardrails(conn, party_id)`` returns the private limits."""

    def __init__(self, db, *, guardrails: Callable = onboarding_guardrails, ttl: timedelta = APPROVAL_TTL,
                 env=None):
        self.db, self.guardrails, self.ttl, self.env = db, guardrails, ttl, env

    # ----- payment mode -------------------------------------------------------------
    def _payment_mode(self, payment_mode: str, run_id: Optional[str]) -> None:
        if payment_mode not in PAYMENT_MODES:
            raise ValueError('payment_mode must be test or real')
        if payment_mode == 'real':
            from commerce.discovery.providers import ProviderError
            from marketplace.zepto_order_gate import resolve_payment_mode
            try:
                resolve_payment_mode('real', self.env)
            except ProviderError as error:
                raise PaymentModeRefused(error.code) from None
            if not (isinstance(run_id, str) and _ID.match(run_id)):
                raise PaymentModeRefused('real_mode_needs_run_id')

    # ----- reads --------------------------------------------------------------------
    @staticmethod
    def _terminal(c, aggregate_id: str) -> Optional[dict]:
        row = c.one("SELECT kind,payload FROM events WHERE aggregate_id=? AND kind IN "
                    "('approval.approved','approval.rejected','approval.consumed','approval.expired') "
                    "ORDER BY created_at DESC,event_id LIMIT 1", (aggregate_id,))
        return {'kind': row['kind'], **loads(row['payload'])} if row else None

    def _grant_status(self, c, approval: Approval, now: datetime) -> str:
        done = self._terminal(c, approval.approval_id)
        if done:
            return 'consumed' if done['kind'] == 'approval.consumed' else 'expired'
        if approval.expires_at <= now:
            event(c, approval.approval_id, 'approval.expired',
                  {'approval_id': approval.approval_id, 'status': 'expired', 'reason': 'ttl'}, now)
            return 'expired'
        return 'live'

    def _grants(self, c, party_id: str, scope: Optional[str] = None) -> list[Approval]:
        sql = "SELECT payload FROM events WHERE kind='approval.granted' AND payload->>'party_id'=?"
        params = [party_id]
        if scope is not None:
            sql, params = sql + " AND payload->>'scope'=?", params + [scope]
        rows = c.all(sql + ' ORDER BY created_at DESC,event_id', tuple(params))
        return [Approval.from_payload(loads(r['payload'])) for r in rows]

    def _request(self, c, request_id: str) -> dict:
        row = c.one("SELECT payload FROM events WHERE aggregate_id=? AND kind='approval.requested'", (request_id,))
        if row is None:
            raise LookupError('Approval request not found')
        return loads(row['payload'])

    def _request_status(self, c, req: dict, now: datetime) -> str:
        done = self._terminal(c, req['request_id'])
        if done:
            return {'approval.approved': 'approved', 'approval.rejected': 'rejected'}.get(done['kind'], 'expired')
        if datetime.fromisoformat(req['expires_at']) <= now:
            event(c, req['request_id'], 'approval.expired',
                  {'request_id': req['request_id'], 'status': 'expired', 'reason': 'ttl'}, now)
            return 'expired'
        return 'pending'

    def _committed(self, c, party_id: str, exclude_scopes, now: datetime) -> int:
        """Paise already approved (live) or spent (consumed) for other scopes of this party."""
        latest = {}
        for a in self._grants(c, party_id):
            latest.setdefault(a.scope, a)
        return sum(a.total_paise for s, a in latest.items()
                   if s not in exclude_scopes and self._grant_status(c, a, now) in ('live', 'consumed'))

    def _view(self, c, req: dict, now: datetime, **extra) -> dict:
        status = self._request_status(c, req, now)
        grants = [a for a in self._grants(c, req['party_id']) if a.request_id == req['request_id']]
        limits = self.guardrails(c, req['party_id'])
        scopes = {x['scope'] for x in req['components']}
        remaining = None if not limits else (limits['party_budget_paise'] - req['total_paise']
                                             - self._committed(c, req['party_id'], scopes, now))
        # budget_remaining_paise is owner-facing only; it is never written to an event.
        return {**req, 'status': status, 'budget_remaining_paise': remaining,
                'approvals': [{**a.view(), 'status': self._grant_status(c, a, now)} for a in grants], **extra}

    # ----- request / approve / reject -----------------------------------------------
    def request(self, party_id: str, mode: Optional[str], components: list[dict], now: datetime, *,
                payment_mode: str = 'test', run_id: Optional[str] = None) -> dict:
        if not (isinstance(party_id, str) and _ID.match(party_id)):
            raise ValueError('party_id must be a plain identifier')
        comps = [check_component(x) for x in components or []]
        if not comps or len({x['scope'] for x in comps}) != len(comps):
            raise ValueError('At least one component, each with a distinct scope')
        self._payment_mode(payment_mode, run_id)
        with self.db.tx() as c:
            limits = self.guardrails(c, party_id)
            mode = mode or (limits or {}).get('approval_mode') or DEFAULT_MODE
            if mode not in MODES:
                raise ValueError(f'Unknown approval mode: {mode}')
            if mode == 'approve_each' and len(comps) > 1 and not {x['scope'] for x in comps} <= PAYMENT_SCOPES:
                raise ValueError('approve_each asks once per selection; send one component per request')
            total = sum(x['total_paise'] for x in comps)
            reason = None
            if mode == 'trusted_within_limits':
                committed = self._committed(c, party_id, {x['scope'] for x in comps}, now)
                if payment_mode == 'real':
                    reason = 'real_mode_needs_human_approval'
                elif not limits:
                    reason = 'no_guardrails'
                elif committed + total > limits['party_budget_paise']:
                    reason = 'over_party_total'
                elif any(x['total_paise'] > limits['per_item_cap_paise'] for x in comps):
                    reason = 'over_item_ceiling'
                else:
                    reason = self._cap_reason(c, party_id, limits, total, now)
            auto = mode == 'trusted_within_limits' and reason is None
            req = {'request_id': 'apr_' + uuid4().hex, 'party_id': party_id, 'mode': mode,
                   'payment_mode': payment_mode, 'run_id': run_id, 'components': comps, 'total_paise': total,
                   'amount': total, 'currency': 'INR', 'status': 'pending', 'escalated': reason is not None,
                   'requested_at': now.isoformat(), 'expires_at': (now + self.ttl).isoformat()}
            event(c, req['request_id'], 'approval.requested', req, now)
            if auto:
                self._issue(c, req, POLICY_APPROVER, now)
            # The escalation reason is returned to the owner only, never stored.
            return self._view(c, req, now, escalation_reason=reason)

    @staticmethod
    def _cap_reason(c, party_id: str, limits: dict, total: int, now: datetime) -> Optional[str]:
        """Order and monthly caps (A3) for trusted mode. Incomplete caps fail closed."""
        from marketplace.guardrails import cap_reasons, from_limits, spend_snapshot
        from marketplace.onboarding import GuardrailsMissing
        try:
            g = from_limits(limits)
        except GuardrailsMissing:
            return 'no_guardrails'
        reasons = cap_reasons(g, spend_snapshot(c, party_buyer(c, party_id), now), amount_paise=total)
        if reasons:
            return reasons[0]
        # A policy approval must be payable by the pay-time gate, which refuses these without a human.
        if total > g.auto_approve_under_paise:
            return 'above_auto_approve'
        if g.ask_new_merchants:  # merchants are not known at request time
            return 'new_merchant'
        return None

    def _issue(self, c, req: dict, approved_by: str, now: datetime) -> list[Approval]:
        issued = []
        for comp in req['components']:
            for old in self._grants(c, req['party_id'], comp['scope']):
                if self._grant_status(c, old, now) == 'live':
                    event(c, old.approval_id, 'approval.expired',
                          {'approval_id': old.approval_id, 'status': 'expired', 'reason': 'superseded'}, now)
            a = Approval('apv_' + uuid4().hex, req['party_id'], comp['scope'], comp['content_hash'],
                         comp['total_paise'], req['mode'], now, now + self.ttl, req['request_id'], approved_by,
                         req['payment_mode'], req['run_id'])
            event(c, a.approval_id, 'approval.granted',
                  {**a.view(), 'amount': a.total_paise, 'currency': 'INR', 'status': 'approved'}, now)
            issued.append(a)
        event(c, req['request_id'], 'approval.approved',
              {'request_id': req['request_id'], 'status': 'approved', 'approved_by': approved_by,
               'mode': req['mode'], 'amount': req['total_paise'], 'count': len(issued)}, now)
        return issued

    def _decide(self, request_id: str, now: datetime, approved_by: Optional[str]) -> dict:
        outcome = None
        with self.db.tx() as c:
            req = self._request(c, request_id)
            status = self._request_status(c, req, now)
            if status == 'expired':
                outcome = ApprovalExpired()
            elif status != 'pending':
                outcome = ApprovalNotPending(status)
            elif approved_by is None:
                event(c, request_id, 'approval.rejected',
                      {'request_id': request_id, 'status': 'rejected', 'mode': req['mode']}, now)
            else:
                self._payment_mode(req['payment_mode'], req['run_id'])  # toggle must still be on
                self._issue(c, req, approved_by, now)
            if outcome is None:
                return self._view(c, req, now)
        raise outcome  # raised after commit so a lazy expiry event is kept

    def approve(self, request_id: str, now: datetime, approved_by: str = 'human') -> dict:
        if not isinstance(approved_by, str) or not _ID.match(approved_by) or approved_by == POLICY_APPROVER:
            raise ValueError('approved_by must be a plain identifier other than "policy"')
        return self._decide(request_id, now, approved_by)

    def reject(self, request_id: str, now: datetime) -> dict:
        return self._decide(request_id, now, None)

    def get(self, request_id: str, now: datetime) -> dict:
        with self.db.tx() as c:
            return self._view(c, self._request(c, request_id), now)

    # ----- ApprovalGate -------------------------------------------------------------
    def require(self, *, party_id: str, scope: str, content_hash: str, total_paise: int, now: datetime,
                payment_mode: str = 'test', run_id: Optional[str] = None) -> Approval:
        self._payment_mode(payment_mode, run_id)
        with self.db.tx() as c:
            same_run = [a for a in self._grants(c, party_id, scope)
                        if a.payment_mode == payment_mode and a.run_id == run_id]
            exact = [a for a in same_run if a.content_hash == content_hash and a.total_paise == total_paise]
            if exact:
                # Re-approving identical content can give grants with the same timestamp, and the
                # event_id tie-break is random: look for a live one instead of trusting the order.
                statuses = [self._grant_status(c, a, now) for a in exact]
                if 'live' in statuses:
                    return exact[statuses.index('live')]
                error = ApprovalConsumed() if statuses[0] == 'consumed' else ApprovalExpired()
            else:
                live = [a for a in same_run if self._grant_status(c, a, now) == 'live']
                for a in live:  # bound to old content: any change invalidates it (re-prompt)
                    event(c, a.approval_id, 'approval.expired',
                          {'approval_id': a.approval_id, 'status': 'expired', 'reason': 'content_changed'}, now)
                error = ApprovalMismatch() if live else ApprovalRequired()
        raise error

    def consume(self, approval_id: str, *, now: datetime) -> None:
        with self.db.tx() as c:
            row = c.one("SELECT payload FROM events WHERE aggregate_id=? AND kind='approval.granted'", (approval_id,))
            if row is None:
                error = ApprovalRequired()
            else:
                a = Approval.from_payload(loads(row['payload']))
                status = self._grant_status(c, a, now)
                if status == 'live':
                    event(c, approval_id, 'approval.consumed',
                          {'approval_id': approval_id, 'content_hash': a.content_hash, 'amount': a.total_paise,
                           'currency': 'INR', 'mode': a.mode, 'status': 'consumed'}, now)
                    return
                error = ApprovalConsumed() if status == 'consumed' else ApprovalExpired()
        raise error

    def live(self, party_id: str, scope: str, now: datetime) -> Optional[Approval]:
        """The newest live (approved, unused, unexpired) approval for this party and scope, if any."""
        with self.db.tx() as c:
            return next((a for a in self._grants(c, party_id, scope) if self._grant_status(c, a, now) == 'live'), None)

    def invalidate(self, party_id: str, scope: str, now: datetime) -> None:
        """The approved content no longer exists (e.g. the cart was emptied): expire live approvals for
        the scope as ``content_changed`` and refuse, so the buyer is asked again."""
        with self.db.tx() as c:
            for a in self._grants(c, party_id, scope):
                if self._grant_status(c, a, now) == 'live':
                    event(c, a.approval_id, 'approval.expired',
                          {'approval_id': a.approval_id, 'status': 'expired', 'reason': 'content_changed'}, now)
        raise ApprovalMismatch()

    def void(self, approval_id: str, *, now: datetime, reason: str = 'payment_failed') -> None:
        """A consumed approval whose payment did not happen (the hold failed and rolled back) is void:
        it no longer counts as spent and cannot be used again. Recorded after the consumption."""
        with self.db.tx() as c:
            row = c.one("SELECT created_at FROM events WHERE aggregate_id=? AND kind='approval.consumed'",
                        (approval_id,))
            if row is None:
                return
            # created_at is TEXT ordered by collation: step to the next whole second so it sorts last.
            consumed = datetime.fromisoformat(row['created_at'])
            at = max(now, consumed.replace(microsecond=0) + timedelta(seconds=1))
            event(c, approval_id, 'approval.expired',
                  {'approval_id': approval_id, 'status': 'expired', 'reason': reason}, at)

    def expire(self, now: datetime) -> int:
        """Sweep: record approval.expired for pending requests and live approvals past their TTL."""
        with self.db.tx() as c:
            before = c.one("SELECT count(*) n FROM events WHERE kind='approval.expired'")['n']
            for r in c.all("SELECT payload FROM events WHERE kind='approval.requested'"):
                self._request_status(c, loads(r['payload']), now)
            for r in c.all("SELECT payload FROM events WHERE kind='approval.granted'"):
                self._grant_status(c, Approval.from_payload(loads(r['payload'])), now)
            return c.one("SELECT count(*) n FROM events WHERE kind='approval.expired'")['n'] - before
