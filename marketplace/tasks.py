"""Task workspace service (Day 4): one generic view over a planned task and everything bought for it.

A task is anything the planner turned into lines; today ``marketplace.party_planner`` makes it and
``task_id`` is the planner's ``party_id``. Lines are grouped by source:

  local           P2P sellers: discovery (identity screening) -> RFQ with sealed quotes ->
                  quotes opened -> negotiation -> deal -> escrow hold under one approval.
  quick_commerce  Zepto: planner lines filled into the buyer's cart (or the in-process fake store
                  when SCOUT_ZEPTO_FAKE=1) -> test-mode dry-run receipt under the same approval.
  ecommerce       not available yet (always empty).

State is append-only in ``events`` (no schema change). Task-level events carry no budget, caps, floors or contact details:

  task.settings            aggregate=task   approval_mode, payment_mode (always test today)
  task.line_sourced        aggregate=task   line_id, need_id, rfq_id
  task.cart_filled         aggregate=task   fill summary without budget shares
  task.cart_line_skipped   aggregate=task   line_id, phrase
  task.approval_requested  aggregate=task   request_id, escalation_reason (owner-only display)
  identity.verified|rejected aggregate=need seller identity screening result
  zepto.receipt            aggregate=task   dry-run receipt
  task.execute_partial     aggregate=task   the cake hold went through but the Zepto step stopped (code only)

Budget, shares, caps and remaining amounts appear only in owner responses built here.

Task flow v2 (I1, ``TaskService(db, llm=, providers=, wallet=, settlement=, meter=, clock=)``): the same
workspace on the shared contracts. Plan with ``plan_request`` (G2); fill quick lines on Zepto and Instamart and
online lines on Shopify through ``CartProvider`` adapters (search -> ``match_items`` -> ``set_items``); local
lines keep the RFQ, negotiated by ``GrokBuyerNegotiator`` / ``GrokSellerAgent``; one approval binds each store
cart to its adapter's managed-lines ``content_hash`` and the deal to ``deal_content_hash``; execute re-checks the
CURRENT guardrails inside the charge's own transaction and pays through the Stripe sandbox wallet (store
stand-in payee or the seller's Connect account). The real store order is never placed. Searches and
negotiations are metered (``{task_id}:{line_id}:{event}:{n}``) and refused with ``out_of_credits`` before any
provider or model call. See the v2 section below for its events.
"""
from __future__ import annotations

import logging
import asyncio
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

import copy
import re
from uuid import uuid4

from commerce.discovery.providers import ProviderError
from marketplace.approvals import MODES, POLICY_APPROVER, ApprovalError, ApprovalService
from marketplace.core.contracts import Cart, CartItem, PlanLine, TaskPlan, paise_to_cents
from marketplace.core.contracts import ProviderError as StoreError
from marketplace.db import event, loads
from marketplace.models import NeedInput
from marketplace.onboarding import step_data
from marketplace.party_api import PRIVATE_KIND, PUBLIC_KIND, PartyService
from marketplace.party_checkout import CAKE_SCOPE, STORE_SCOPE, PartyCheckout, store_component, zepto_lines
from marketplace.party_planner import PartyPlan
from marketplace.payments.wallet import InsufficientWalletBalance
from marketplace.sellers import SELLERS, SellerDesk
from marketplace.sellers.seed import CAKE_CATEGORY
from marketplace.service import Marketplace, deal_content_hash
from marketplace.zepto_approval import SCOPE as ZEPTO_SCOPE
from marketplace.zepto_cart import ZeptoCart, cart_hash
from marketplace.zepto_fake import STORE_LABEL, FakeZeptoConnections, FakeZeptoStore, fake_enabled
from marketplace.zepto_order_gate import REAL_MODE_DEFERRED, resolve_payment_mode
from marketplace.zepto_party import FEES_NOTE, ZeptoPartyCart

SETTINGS_KIND, SOURCED_KIND = 'task.settings', 'task.line_sourced'
FILLED_KIND, SKIP_KIND, APPROVAL_KIND = 'task.cart_filled', 'task.cart_line_skipped', 'task.approval_requested'
RECEIPT_KIND = 'zepto.receipt'
PARTIAL_KIND = 'task.execute_partial'
OVER_BUDGET = 'This would take the task over its budget; remove something or raise the budget'
OVER_ITEM_CAP = 'This deal is above your per-item limit'
IDENTITY_KINDS = ('identity.verified', 'identity.rejected')
QUOTE_WINDOW_ENV = 'SCOUT_TASK_QUOTE_WINDOW_SECONDS'
DEFAULT_QUOTE_WINDOW = 8  # seconds the sealed RFQ stays open: room for seller quotes over a hosted database and model
STAGES = ('plan', 'source', 'approve', 'pay', 'deliver', 'done')
REAL_REASONS = {'real_mode_forbidden_in_ci': 'Real payments are disabled in CI and tests',
                'real_mode_not_enabled': 'Real payments are not enabled on this server',
                REAL_MODE_DEFERRED: 'Payment method not chosen'}
PROVIDER_MESSAGES = {
    'zepto_session_expired': 'Your Zepto session expired; reconnect Zepto',
    'delivery_address_required': 'Choose a Zepto delivery address first',
    'zepto_not_connected': 'Link a Zepto account in onboarding, or run with the demo store',
    'cart_not_approvable': 'The cart has items without a price; it cannot be approved',
    **REAL_REASONS}
LIVE_DEAL_STATES = ('AGREED', 'HELD', 'CONFIRMED', 'RELEASED', 'DISPUTED')
SPENT_DEAL_STATES = ('HELD', 'CONFIRMED', 'RELEASED', 'DISPUTED')  # money held or paid out
PAYMENT_FAILED = 'The payment did not go through; nothing was charged. Try again.'
STOP_MESSAGES = {'approval_mismatch': 'The cart changed after you approved it; approve again',
                 'approval_expired': 'The approval expired; approve again',
                 'approval_required': 'The cart needs an approval', 'approval_consumed': 'The approval was already used'}


log = logging.getLogger(__name__)

class TaskError(Exception):
    """A refusal with a stable code; messages are fixed text, never request content."""

    def __init__(self, code: str, message: str, status: int = 409):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def _rupees(paise: Optional[int]) -> str:
    if paise is None:
        return '—'
    whole, rest = divmod(int(paise), 100)
    s = str(whole)
    if len(s) > 3:  # Indian grouping: 1,23,456
        head, tail = s[:-3], s[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        s = ','.join([head] + groups if head else groups) + ',' + tail
    return f'₹{s}' + (f'.{rest:02d}' if rest else '')


# ----- local line kinds (data-driven; add a kind to source another local line) -------------------
@dataclass(frozen=True)
class LocalKind:
    category: str
    scope: str
    rails: tuple[str, ...]
    need: Callable[[PartyPlan, object], dict]     # -> NeedInput fields (text, attributes, hard_attributes)
    title: Callable[[object], str]
    detail: Callable[[object], str]
    checks: Callable[[object], list[str]] = field(default=lambda line: [])


def _slot(c: dict) -> str:
    if not c.get('delivery_date'):
        return ''
    day = datetime.fromisoformat(c['delivery_date']).strftime('%a %d %b')
    return f'{day} {c.get("delivery_window", "")}'.strip()


def _cake_need(plan: PartyPlan, line) -> dict:
    c = line.constraints
    hard = {'flavour': c['flavour']}
    if c.get('eggless'):  # only a positive requirement narrows the shops
        hard['eggless'] = 'true'
    attrs = {k: str(c[k]) for k in ('guests', 'message', 'delivery_date', 'delivery_window') if c.get(k) not in (None, '')}
    return dict(text=f'Custom {plan.occasion} cake', attributes=attrs, hard_attributes=hard)


def _cake_title(line) -> str:
    phrase = line.items[0].phrase if line.items else 'Cake'
    return phrase + (' · eggless' if line.constraints.get('eggless') else '')


def _cake_detail(line) -> str:
    c = line.constraints
    parts = [f'Deliver {_slot(c)}' if _slot(c) else '', f'{c["guests"]} guests' if c.get('guests') else '',
             f'“{c["message"]}”' if c.get('message') else '']
    return ' · '.join(p for p in parts if p)


def _cake_checks(line) -> list[str]:
    c = line.constraints
    return [x for x in ('Eggless' if c.get('eggless') else '', 'Message' if c.get('message') else '',
                        f'{_slot(c)} slot' if _slot(c) else '') if x]


LOCAL_KINDS: dict[str, LocalKind] = {
    'cake': LocalKind(CAKE_CATEGORY, CAKE_SCOPE, ('crypto',), _cake_need, _cake_title, _cake_detail, _cake_checks),
}


# ----- Zepto access ------------------------------------------------------------------------------
@dataclass
class ZeptoAccess:
    cart: ZeptoCart
    filler: ZeptoPartyCart
    owner: str
    store_label: str


@dataclass
class Task:
    plan: PartyPlan
    text: str
    created_at: str
    rows: list[dict]

    def latest(self, kind: str) -> Optional[dict]:
        return next((r['payload'] for r in reversed(self.rows) if r['kind'] == kind), None)

    def all(self, kind: str) -> list[dict]:
        return [r['payload'] for r in self.rows if r['kind'] == kind]

    def sourced(self) -> dict[str, dict]:
        return {p['line_id']: p for p in self.all(SOURCED_KIND)}

    def skipped(self) -> set[tuple[str, str]]:
        return {(p['line_id'], p['phrase']) for p in self.all(SKIP_KIND)}

    def line(self, line_id: str):
        line = next((l for l in self.plan.lines if l.line_id == line_id), None)
        if line is None:
            raise LookupError('Line not found')
        return line

    @property
    def task_id(self) -> str:
        return self.plan.party_id


@dataclass
class FlowTask(Task):
    """A v2 task: ``plan`` is a contracts.TaskPlan (tiers quick / ecommerce / local)."""

    @property
    def task_id(self) -> str:
        return self.plan.task_id


def _is_local(line) -> bool:
    return getattr(line, 'tier', None) == 'local' or getattr(line, 'source_tier', None) == 'p2p'


# ----- task flow v2 (I1): the shared contracts ----------------------------------------------------
# Extra events (aggregate=task unless noted). None carries a budget, cap, floor, credit balance or card data:
#   party.private (v=2)     the TaskPlan and request text (owner-only, like the v1 plan)
#   task.planned            planner ('model'|'template'), line tiers and phrases
#   task.metered            line_id, event, n: the per-line counter behind each meter idempotency key
#   task.searched           line_id, provider, candidates, pick (with its reason), error code
#   task.cart               provider, the adapter's Cart (managed lines only) after set_items
#   task.quick_choice       provider the quick-commerce lines are bought from
#   task.negotiated         line_id, negotiator ('grok'|'rules') for the buyer and the seller
#   task.agent_warning      source, fixed text (model/provider error text is never stored)
#   task.approval_refused   scope, guardrail reason codes (at approval)
#   task.payment            scope, kind, payee, payment_intent_id, status, amounts and fee (receipt)
#   task.payment_refused    scope, guardrail reason codes (at payment; nothing charged)
#   task.store_order        provider, order_placed=False (the real store order is never placed)
#   task.refunded           scope, payment_intent_id, reason code
#   task.item_rejected / task.item_swapped   line_id (taste signals go to taste_store.record_signal)
#   cart.managed            aggregate=buyer: provider, seq, the adapter's managed lines and Shopify cart ids
FLOW_VERSION = 2
DEFAULT_FEE_BPS = 500
VIEW_KEYS = ('task_id', 'buyer_id', 'title', 'request_text', 'created_at', 'stage', 'budget', 'settings', 'groups',
             'lines', 'agent', 'approval', 'receipts', 'next_actions')
PLANNED_KIND, METERED_KIND, SEARCHED_KIND = 'task.planned', 'task.metered', 'task.searched'
CART_KIND, CHOICE_KIND, NEGOTIATED_KIND = 'task.cart', 'task.quick_choice', 'task.negotiated'
WARNING_KIND, APPROVAL_REFUSED_KIND = 'task.agent_warning', 'task.approval_refused'
PAID_KIND, REFUSED_KIND, STORE_ORDER_KIND, REFUND_KIND = 'task.payment', 'task.payment_refused', 'task.store_order', 'task.refunded'
REJECT_KIND, SWAP_KIND, MANAGED_KIND = 'task.item_rejected', 'task.item_swapped', 'cart.managed'
PENDING_KIND = 'task.payment_pending'
QUICK_STORES, ONLINE_STORES = ('zepto', 'instamart'), ('shopify',)
STORE_LABELS = {'zepto': 'Zepto', 'instamart': 'Instamart', 'shopify': 'Shopify stores'}
OUT_OF_CREDITS = 'You are out of credits; buy credits so your agent can keep searching and negotiating'
PAYMENT_REFUSED = 'Payment refused by your current limits; nothing was charged'
INSUFFICIENT_WALLET = 'Your Scout wallet balance is too low for this payment; add money and try again'
PAYMENT_PENDING = ('The payment is still being confirmed. Approve again to retry; '
                   'Scout re-checks the same payment and never charges twice')
OVER_LIMITS = 'This is outside your current limits; change the cart or your limits'
SAFE_WARNINGS = {  # the only warning texts shown anywhere; exception text never leaves the backend
    'model negotiator unavailable': 'Model negotiator unavailable; used rules',
    'model planner unavailable': 'Model planner unavailable; used the template',
    'max rounds reached': 'Max negotiation rounds reached; closing at the current ask',
    'model price clamped': 'Model price corrected by code',
    'template planner did not recognise': 'The template planner did not recognise this request',
    'model unavailable': 'Model unavailable',
    'walked away': 'The ask stayed above your limit, so your agent walked away',
    'unchosen store not cleared': "Scout's items in the store you did not choose could not be removed",
}
REASON_TEXT = {'over_monthly_cap': 'over your monthly limit', 'over_order_cap': 'over your per-order limit',
               'over_merchant_cap': 'over your per-store limit', 'blocked_category': 'a category you blocked',
               'new_merchant': 'a new store needs your approval', 'above_auto_approve': 'needs your approval',
               'guardrails_missing': 'limits not set'}


def safe_warning(text: str) -> str:
    """Model/provider warnings may embed exception text: show only a fixed sentence for a known kind."""
    low = str(text).lower()
    return next((v for k, v in SAFE_WARNINGS.items() if low.startswith(k)), 'Agent note')


def dashboard_url(payment_intent_id: str) -> str:
    return f'https://dashboard.stripe.com/test/payments/{payment_intent_id}'


def ledger_summary(split: dict, refunded: bool = False) -> str:
    """Buyer-facing words for a ledger charge: Scout holds the money and the payee's payout is pending (never
    claimed as paid out)."""
    if refunded:
        return f"Refunded {_rupees(split['gross_paise'])} · payout to {split['payee_name']} cancelled"
    return (f"Paid {_rupees(split['gross_paise'])} to Scout · {_rupees(split['net_paise'])} to {split['payee_name']} "
            f"(payout pending) · Scout fee {_rupees(split['fee_paise'])}")


def _split_view(paid: dict, refunded: bool) -> dict:
    split = paid.get('payout')
    if not split:
        return {}
    return {'currency': 'inr', 'gross_paise': split['gross_paise'], 'fee_paise': split['fee_paise'],
            'net_paise': split['net_paise'], 'payee_name': split['payee_name'],
            'payout_status': 'reversed' if refunded else 'pending', 'summary': ledger_summary(split, refunded)}


def _item_key(item: CartItem) -> str:
    """Stores agree on the variant id (Shopify carts report the variant as the product)."""
    return item.variant_id or item.product_id


def _line_title(line) -> str:
    return getattr(line, 'phrase', None) or str(getattr(line, 'kind', 'Line')).replace('_', ' ').capitalize()


class GuardedSettlement:
    """Settlement wrapper for task deals: right before the charge, inside the hold's own transaction, the approval
    is tied to this exact deal and the buyer's CURRENT guardrails are re-checked (``ensure_payable``)."""

    def __init__(self, inner, db):
        self.inner, self.db = inner, db
        self.context: dict[str, dict] = {}  # deal_id -> approval facts, set by the task for one hold

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def status(self, c, deal_id):
        return self.inner.status(c, deal_id)

    def release(self, c, deal, now):
        return self.inner.release(c, deal, now)

    def refund(self, c, deal, now):
        return self.inner.refund(c, deal, now)

    def hold(self, c, deal, now):
        from marketplace.guardrails import ensure_payable
        ctx = self.context.get(deal['deal_id'])
        if ctx is None:
            raise ValueError('This deal is paid only through its task approval')
        if ctx['total_paise'] != int(deal['amount']) or ctx['content_hash'] != deal_content_hash(deal):
            raise ValueError('The approved amount or seller does not match this charge')
        seller = c.one('SELECT a.name FROM listings l JOIN agents a ON a.agent_id=l.agent_id WHERE l.listing_id=?',
                       (deal['listing_id'],))
        ensure_payable(self.db, ctx['buyer_id'], amount_paise=int(deal['amount']), merchant=seller['name'],
                       category=ctx.get('category'), now=now, human_approved=ctx['human_approved'], conn=c)
        return self.inner.hold(c, deal, now)


class GrokSellerDesk(SellerDesk):
    """Simulated sellers answer through GrokSellerAgent (the model words and suggests; the policy floor decides)."""

    def __init__(self, verifier=None, llm=None, db=None):
        super().__init__(verifier)
        self.llm, self.last, self.db = llm, None, db

    def respond(self, listing, history, current, bid):
        from marketplace.agents.negotiators import GrokSellerAgent
        record = self.record(listing['agent_id'])
        if record is None:
            return self._respond_business(listing, history, current, bid)
        agent = GrokSellerAgent(self.llm, record.policy, persona=record.name)
        reply = agent.respond(history, current, bid)
        self.last = agent
        return reply

    def _respond_business(self, listing, history, current, bid):
        """A business seller from the database: policy built in code from its stored floor; the model sees only the
        listing's public fields, the thread and the persona as quoted data."""
        from marketplace.agents.negotiators import GrokSellerAgent
        from marketplace.business import load_persona, persona_for_model
        from marketplace.sellers.negotiation import ListingFloorPolicy
        persona = load_persona(self.db, listing['agent_id']) if self.db is not None else None
        if persona is None:
            return None
        policy = ListingFloorPolicy(floor_paise=int(listing['min_acceptable_price']))
        public = {'title': str(listing['title'])[:120], 'category': str(listing['category'])}
        agent = GrokSellerAgent(self.llm, policy, persona=persona_for_model(persona), listing=public)
        reply = agent.respond(history, current, bid)
        self.last = agent
        return reply


def _cart(payload: Optional[dict]) -> Optional[Cart]:
    return Cart.model_validate(payload['cart']) if payload else None


class _FlowV2:
    """TaskService methods for v2 tasks (``FlowTask``). Mixed into TaskService."""

    # ----- plumbing -------------------------------------------------------------------------------
    def _store(self, name: str):
        provider = (self.providers or {}).get(name)
        if provider is None:
            raise TaskError('invalid_request', 'That store is not available', 422)
        return provider

    def _restore(self, name: str, owner: str) -> None:
        """Load the adapter's managed lines (and Shopify cart ids) for this owner from the event log, so a restart
        neither orphans Scout's lines nor adopts the user's."""
        provider = self._store(name)
        with self.db.tx() as c:
            rows = c.all("SELECT payload FROM events WHERE aggregate_id=? AND kind=? AND payload->>'provider'=?",
                         (owner, MANAGED_KIND, name))
        if not rows:
            return
        snap = max((loads(r['payload']) for r in rows), key=lambda p: p['seq'])
        managed = getattr(provider, 'managed', None)
        if isinstance(managed, dict) and 'managed' in snap:
            managed[owner] = set(snap['managed'])
        carts = getattr(provider, 'carts', None)
        if isinstance(carts, dict) and 'carts' in snap:
            for key in [k for k in carts if k[0] == owner]:
                del carts[key]
            carts.update({(owner, domain): cid for domain, cid in snap['carts'].items()})

    def _persist(self, name: str, owner: str) -> None:
        provider = self._store(name)
        snap = {}
        if isinstance(getattr(provider, 'managed', None), dict):
            snap['managed'] = sorted(provider.managed.get(owner, set()))
        if isinstance(getattr(provider, 'carts', None), dict):
            snap['carts'] = {k[1]: v for k, v in sorted(provider.carts.items()) if k[0] == owner}
        if not snap:
            return
        with self.db.tx() as c:
            rows = c.all("SELECT payload FROM events WHERE aggregate_id=? AND kind=? AND payload->>'provider'=?",
                         (owner, MANAGED_KIND, name))
            last = max((loads(r['payload']) for r in rows), key=lambda p: p['seq'], default=None)
            if last is not None and {k: last.get(k) for k in snap} == snap:
                return
            event(c, owner, MANAGED_KIND, {'provider': name, 'seq': (last or {}).get('seq', 0) + 1, **snap},
                  self.clock())

    def _cart_call(self, name: str, owner: str, call):
        """Run one cart call with the adapter's persisted state loaded first and saved after (even on failure:
        the adapters record the intended managed set before writing)."""
        self._restore(name, owner)
        try:
            return self._run(call(self._store(name)))
        finally:
            self._persist(name, owner)

    def _customer(self, buyer_id: str) -> Optional[str]:
        with self.db.tx() as c:
            row = c.one('SELECT stripe_customer_id FROM buyer_agents WHERE buyer_id=?', (buyer_id,))
        return (row or {}).get('stripe_customer_id')

    def _gate(self, buyer_id: str, meter_event: str, units: int = 1) -> None:
        """Refuse a paid action before any provider or model call when the credits cannot cover it."""
        from marketplace.payments.billing import EVENT_CREDITS, has_credits, plan_for
        cost = EVENT_CREDITS[meter_event] * units
        if meter_event == 'consumer_search' and plan_for(buyer_id, db=self.db) == 'plus':
            cost = 0  # Plus includes searches (Stripe meters the overage)
        if cost and not has_credits(buyer_id, cost, db=self.db):
            raise TaskError('out_of_credits', OUT_OF_CREDITS, 402)

    def _meter(self, task: 'FlowTask', line_id: str, meter_event: str, customer: Optional[str], *,
               key: Optional[str] = None, deal_id: Optional[str] = None, **extra) -> Optional[str]:
        """Record one metered action. The key comes from the action: ``{task_id}:{line_id}:{event}:{n}``, n being
        this line's deterministic counter for the event (kept in task.metered, assigned under the tx lock).

        With ``deal_id`` the action is once per deal: if a metered event for this event and deal already exists, the
        event and the Stripe call are both skipped (returns None). Pass ``key`` to fix the Stripe idempotency key."""
        with self.db.tx() as c:
            if deal_id and c.one("SELECT 1 x FROM events WHERE aggregate_id=? AND kind=? AND payload->>'event'=? "
                                 "AND payload->>'deal_id'=?", (task.task_id, METERED_KIND, meter_event, deal_id)):
                return None
            n = c.one("SELECT count(*) n FROM events WHERE aggregate_id=? AND kind=? AND payload->>'line_id'=? "
                      "AND payload->>'event'=?", (task.task_id, METERED_KIND, line_id, meter_event))['n'] + 1
            event(c, task.task_id, METERED_KIND, {'line_id': line_id, 'event': meter_event, 'n': n,
                                                  **({'deal_id': deal_id} if deal_id else {}), **extra},
                  self.clock())
        key = key or f'{task.task_id}:{line_id}:{meter_event}:{n}'
        if customer:
            self.meter.record(stripe_customer_id=customer, event=meter_event, idempotency_key=key)
        return key

    def _within_reach_cap(self, task: 'FlowTask', line_id: str, rfq_id: str, ranked: list[str]) -> list[str]:
        """Keep the first N sellers (``ranked`` is discovery's ranking) the buyer's daily limit still allows.

        ``max_business_reach_per_day`` is the buyer's guardrail (A3): it counts this buyer's ``business_reach``
        events in today's IST calendar day, across all sellers and tasks. Sellers beyond the remaining slots are
        skipped for this RFQ (no outreach, no metering) with one timeline note that names no numbers."""
        from marketplace.guardrails import IST
        buyer_id = task.plan.buyer_id
        cap = self._guardrails(buyer_id).max_business_reach_per_day
        now = self.clock()
        day_start = now.astimezone(IST).replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = day_start + timedelta(days=1)
        with self.db.tx() as c:
            used = c.one("SELECT count(*) n FROM events e WHERE e.kind=? AND e.payload->>'event'='business_reach' "
                         "AND e.created_at::timestamptz >= ? AND e.created_at::timestamptz < ? AND EXISTS "
                         "(SELECT 1 FROM events p WHERE p.aggregate_id=e.aggregate_id AND p.kind=? "
                         "AND p.payload->'plan'->>'buyer_id'=?)",
                         (METERED_KIND, day_start, day_end, PRIVATE_KIND, buyer_id))['n']
            kept, skipped = ranked[:max(0, cap - used)], ranked[max(0, cap - used):]
            for agent_id in skipped:
                c.execute('DELETE FROM rfq_candidates WHERE rfq_id=? AND listing_id IN '
                          '(SELECT listing_id FROM listings WHERE agent_id=?)', (rfq_id, agent_id))
            if skipped:
                event(c, task.task_id, WARNING_KIND,
                      {'source': 'business_reach', 'line_id': line_id,
                       'text': 'Some sellers were skipped to respect your daily limit'}, now)
        return kept

    def _seller_customer(self, agent_id: str, task_id: str) -> Optional[str]:
        """The business's Stripe customer (business_reach and deal_closed are billed to the business)."""
        import json as _json
        from marketplace.payments.stripe_client import SCOUT_ENV
        key = f'seller_cus:{agent_id}'
        with self.db.tx() as c:
            row = c.one('SELECT object_id FROM stripe_objects WHERE key=?', (key,))
            agent = c.one('SELECT name FROM agents WHERE agent_id=?', (agent_id,))
        if row:
            return row['object_id']
        if self.stripe is None or agent is None:
            return None
        customer = self.stripe.v1.customers.create(
            params={'name': agent['name'], 'metadata': {'seller_id': agent_id, 'scout_env': SCOUT_ENV, 'task_id': task_id}},
            options={'idempotency_key': key})
        cid = customer['id'] if isinstance(customer, dict) else customer.id
        with self.db.durable_tx() as c:
            c.execute('INSERT INTO stripe_objects(kind,key,object_id,payload) VALUES(?,?,?,?::jsonb) '
                      'ON CONFLICT(key) DO NOTHING', ('customer', key, cid, _json.dumps({'seller_id': agent_id})))
        return cid

    def _warn(self, task_id: str, source: str, warnings) -> None:
        texts = list(dict.fromkeys(safe_warning(w) for w in warnings or []))
        if texts:
            with self.db.tx() as c:
                for text in texts:
                    event(c, task_id, WARNING_KIND, {'source': source, 'text': text}, self.clock())

    def _taste(self, buyer_id: str, line: PlanLine) -> dict:
        from marketplace.taste_store import load_taste, taste_for_line
        with self.db.tx() as c:
            return taste_for_line(load_taste(c, buyer_id), line)

    # ----- create ---------------------------------------------------------------------------------
    def _v2_create(self, buyer_id: str, text: str, origin: Optional[str] = None) -> dict:
        from marketplace.agents.planner import plan_request
        task_id = 'task-' + uuid4().hex[:16]
        probe = PlanLine(line_id=f'{task_id}:plan', phrase='plan', tier='quick', quantity=1)
        taste = self._taste(buyer_id, probe)  # the only taste a model sees: taste_for_line output
        hard = {d: 'true' for d in taste.get('dietary', [])}
        if taste.get('allergens'):
            hard['allergens'] = ','.join(taste['allergens'])
        plan = plan_request(task_id=task_id, buyer_id=buyer_id, text=text, taste=taste, hard_constraints=hard,
                            llm=self.llm)
        if not plan.lines:
            raise TaskError('invalid_request', 'Scout could not plan this request; say what you want to buy', 422)
        now = self.clock()
        with self.db.tx() as c:
            event(c, task_id, PRIVATE_KIND, {'v': FLOW_VERSION, 'plan': plan.model_dump(mode='json'), 'text': text}, now)
            planned = {'planner': plan.planner, 'lines': [
                {'line_id': l.line_id, 'tier': l.tier, 'phrase': l.phrase, 'quantity': l.quantity} for l in plan.lines]}
            if origin:  # an idempotency handle from the caller (watchers): lets it find this task again
                planned['origin'] = origin
            event(c, task_id, PLANNED_KIND, planned, now)
        self._warn(task_id, 'planner', plan.warnings)
        return self.view(task_id)

    # ----- fill (quick + online stores) -----------------------------------------------------------
    @staticmethod
    def _stores_for(line: PlanLine) -> tuple[str, ...]:
        return QUICK_STORES if line.tier == 'quick' else ONLINE_STORES if line.tier == 'ecommerce' else ()

    @staticmethod
    def _rejected(task: 'FlowTask') -> set[str]:
        return {p['line_id'] for p in task.all(REJECT_KIND)}

    @staticmethod
    def _searched(task: 'FlowTask') -> dict[tuple[str, str], dict]:
        return {(p['line_id'], p['provider']): p for p in task.all(SEARCHED_KIND)}

    @staticmethod
    def _carts(task: 'FlowTask') -> dict[str, Cart]:
        out = {}
        for p in task.all(CART_KIND):
            out[p['provider']] = Cart.model_validate(p['cart'])
        return out

    def _picks_for(self, task: 'FlowTask', name: str) -> list[CartItem]:
        searched, rejected = self._searched(task), self._rejected(task)
        out = []
        for line in task.plan.lines:
            rec = searched.get((line.line_id, name))
            if line.line_id not in rejected and rec and rec.get('pick'):
                out.append(CartItem.model_validate(rec['pick']))
        return out

    def _set_cart(self, task: 'FlowTask', name: str) -> Cart:
        items = self._picks_for(task, name)
        cart = self._cart_call(name, task.plan.buyer_id, lambda p: p.set_items(task.plan.buyer_id, items))
        with self.db.tx() as c:
            event(c, task.task_id, CART_KIND, {'provider': name, 'cart': cart.model_dump(mode='json')}, self.clock())
        return cart

    def _v2_fill(self, task: 'FlowTask', provider: Optional[str]) -> dict:
        from marketplace.agents.matcher import match_items
        buyer, rejected = task.plan.buyer_id, self._rejected(task)
        names = [n for n in QUICK_STORES + ONLINE_STORES if n in (self.providers or {}) and provider in (None, n)]
        work = [(n, [l for l in task.plan.lines if n in self._stores_for(l) and l.line_id not in rejected])
                for n in names]
        work = [(n, lines) for n, lines in work if lines]
        if not work:
            raise TaskError('invalid_state', 'There are no store lines to fill')
        self._gate(buyer, 'consumer_search', sum(len(lines) for _, lines in work))  # before any provider call
        customer = self._customer(buyer)
        for name, lines in work:
            store, failed = self._store(name), None
            for line in lines:
                self._gate(buyer, 'consumer_search')
                try:
                    candidates = self._run(store.search(buyer, line.phrase))
                except StoreError as error:  # only this store's lines are marked; the others continue
                    failed = error.code
                    with self.db.tx() as c:
                        event(c, task.task_id, SEARCHED_KIND, {'line_id': line.line_id, 'provider': name,
                                                               'candidates': [], 'pick': None, 'error': error.code},
                              self.clock())
                    break
                self._meter(task, line.line_id, 'consumer_search', customer, provider=name)
                pick = match_items(line=line, candidates=candidates, taste=self._taste(buyer, line), llm=self.llm)
                if pick is not None:
                    pick = pick.model_copy(update={'quantity': line.quantity})
                with self.db.tx() as c:
                    event(c, task.task_id, SEARCHED_KIND, {
                        'line_id': line.line_id, 'provider': name, 'error': None,
                        'candidates': [x.model_dump(mode='json') for x in candidates[:10]],
                        'pick': pick.model_dump(mode='json') if pick else None}, self.clock())
            if failed is None:
                try:
                    self._set_cart(self.load(task.task_id), name)
                except StoreError as error:
                    with self.db.tx() as c:
                        event(c, task.task_id, SEARCHED_KIND, {'line_id': lines[0].line_id, 'provider': name,
                                                               'candidates': [], 'pick': None, 'error': error.code},
                              self.clock())
        return self.view(task.task_id)

    def choose_store(self, task_id: str, provider: str) -> dict:
        task = self.load(task_id)
        if not isinstance(task, FlowTask) or provider not in QUICK_STORES or provider not in self._carts(task):
            raise TaskError('invalid_state', 'That store has no cart for this task')
        with self.db.tx() as c:
            event(c, task_id, CHOICE_KIND, {'provider': provider}, self.clock())
        return self.view(task_id)

    def _quick_choice(self, task: 'FlowTask') -> Optional[str]:
        carts = {n: c for n, c in self._carts(task).items() if n in QUICK_STORES and c.items}
        chosen = (task.latest(CHOICE_KIND) or {}).get('provider')
        if chosen in carts:
            return chosen
        if not carts:
            return None
        covered = {n: len(self._picks_for(task, n)) for n in carts}
        return min(carts, key=lambda n: (-covered[n], carts[n].subtotal_paise, QUICK_STORES.index(n)))

    def _line_of(self, task: 'FlowTask', name: str, item: CartItem) -> Optional[PlanLine]:
        for (line_id, provider), rec in self._searched(task).items():
            pick = rec.get('pick')
            if provider == name and pick and _item_key(CartItem.model_validate(pick)) == _item_key(item):
                return task.line(line_id)
        return None

    def _signal(self, buyer_id: str, kind: str, item: CartItem, line: PlanLine) -> None:
        from marketplace.taste_store import record_signal
        with self.db.tx() as c:
            record_signal(c, buyer_id, kind=kind, item=item, line=line, now=self.clock())

    def reject_item(self, task_id: str, line_id: str) -> dict:
        task = self.load(task_id)
        if not isinstance(task, FlowTask):
            raise TaskError('invalid_state', 'This task has no item picks')
        line = task.line(line_id)
        if line.tier == 'local' or line_id in self._rejected(task):
            raise TaskError('invalid_state', 'This line has no item to remove')
        picks = [(n, rec['pick']) for (lid, n), rec in self._searched(task).items() if lid == line_id and rec.get('pick')]
        with self.db.tx() as c:
            event(c, task_id, REJECT_KIND, {'line_id': line_id}, self.clock())
        for name, pick in picks:
            self._signal(task.plan.buyer_id, 'rejected', CartItem.model_validate(pick), line)
        task = self.load(task_id)
        for name in {n for n, _ in picks if n in self._carts(task)}:
            self._set_cart(task, name)
        return self.view(task_id)

    def swap_item(self, task_id: str, line_id: str, provider: str, product_id: str, variant_id: Optional[str]) -> dict:
        task = self.load(task_id)
        if not isinstance(task, FlowTask):
            raise TaskError('invalid_state', 'This task has no item picks')
        line = task.line(line_id)
        rec = self._searched(task).get((line_id, provider))
        new = next((CartItem.model_validate(x) for x in (rec or {}).get('candidates', [])
                    if (x['product_id'], x['variant_id']) == (product_id, variant_id)), None)
        if new is None:
            raise LookupError('Item not found for this line')
        new = new.model_copy(update={'quantity': line.quantity, 'reason': 'you chose this item'})
        old = CartItem.model_validate(rec['pick']) if rec.get('pick') else None
        with self.db.tx() as c:
            event(c, task_id, SWAP_KIND, {'line_id': line_id, 'provider': provider}, self.clock())
            event(c, task_id, SEARCHED_KIND, {**rec, 'pick': new.model_dump(mode='json')}, self.clock())
        if old is not None and (old.product_id, old.variant_id) != (product_id, variant_id):
            self._signal(task.plan.buyer_id, 'swapped', old, line)
        self._set_cart(self.load(task_id), provider)
        return self.view(task_id)

    def taste_suggestions(self, task_id: str) -> list[dict]:
        """Taste proposals from this task's request and the buyer's signals (never saved here). A model failure
        is recorded on the task timeline as a fixed, non-sensitive note."""
        from marketplace.agents.taste import propose_taste
        task = self.load(task_id)
        with self.db.tx() as c:
            profile = loads((c.one('SELECT taste_profile FROM buyer_agents WHERE buyer_id=?',
                                   (task.plan.buyer_id,)) or {}).get('taste_profile') or '{}')
        signals = [{'category': r.get('category'), 'value': r.get('value'), 'counts': r.get('counts')}
                   for r in profile.get('taste_signals') or []]
        errors: list[str] = []
        out = propose_taste(chat=[task.text], signals=signals, llm=self.llm, on_error=errors)
        self._warn(task_id, 'taste', errors)
        return [s.model_dump() for s in out]

    # ----- local lines ----------------------------------------------------------------------------
    def _local_need(self, task: 'FlowTask', line: PlanLine, cap: int, now: datetime) -> NeedInput:
        """Cake need from code-side extraction (flavour, guests, date, city); the model never sets these."""
        from marketplace.onboarding import CITY_ALIASES
        from marketplace.party_planner import DEFAULT_GUESTS, delivery_slot, extract_event_at, extract_guests
        from marketplace.sellers.cake_menu import CRUMBS_MENU
        text, phrase = task.text, line.phrase.lower()
        profile = self._profile(task.plan.buyer_id)
        flavours = sorted(CRUMBS_MENU.flavours, key=len, reverse=True)
        liked = (step_data(profile, 'taste') or {}).get('favourite_flavours') or []
        flavour = next((f for f in flavours if f in phrase), None) or next((f for f in flavours if f in text.lower()), None) \
            or next((f for f in liked if f in CRUMBS_MENU.flavours), 'chocolate')
        eggless = 'eggless' in phrase or str(line.hard_constraints.get('eggless', '')).lower() == 'true'
        guests = extract_guests(text) or DEFAULT_GUESTS
        event_at = extract_event_at(text, now)
        slot, window = delivery_slot(event_at)
        word = next((c for c in sorted(CITY_ALIASES, key=len, reverse=True) if re.search(rf'\b{c}\b', text.lower())), None)
        about = step_data(profile, 'about_you') or {}
        city = CITY_ALIASES.get(word) if word else CITY_ALIASES.get(str(about.get('city', '')).lower(), 'Bengaluru')
        hard = {'flavour': flavour, **({'eggless': 'true'} if eggless else {})}
        kind = LOCAL_KINDS['cake']
        return NeedInput(buyer_id=task.plan.buyer_id, city=city if city in ('Mumbai', 'Bengaluru', 'Delhi') else 'Bengaluru',
                         category_path=kind.category, local_only=True, text=f'Custom {line.phrase}'[:200],
                         attributes={'guests': str(guests), 'delivery_date': slot.isoformat(), 'delivery_window': window},
                         hard_attributes=hard,
                         limits=dict(max_amount=cap, allowed_rails=list(kind.rails),
                                     expires_at=max(event_at, now + timedelta(hours=1))))

    def _guardrails(self, buyer_id: str):
        from marketplace.guardrails import load as load_guardrails
        from marketplace.onboarding import GuardrailsMissing
        try:
            with self.db.tx() as c:
                return load_guardrails(c, buyer_id)
        except GuardrailsMissing:
            raise TaskError('guardrails_missing', 'Set your spending limits in onboarding first') from None

    def _v2_source(self, task: 'FlowTask', line_id: str) -> dict:
        line = task.line(line_id)
        if line.tier != 'local':
            raise TaskError('invalid_state', 'This line is not sourced from local sellers')
        if (line.category or '').lower() not in ('cake', 'cakes', 'bakery') and 'cake' not in line.phrase.lower():
            raise TaskError('no_sellers', 'No local seller on Scout covers this line yet')
        rec = task.sourced().get(line_id)
        if rec is not None:
            with self.db.tx() as c:
                s = self._local_state(c, rec)
            if self._local_status(rec, s) != 'planned':
                self._open_if_due(s['rfq'])
                return self.view(task.task_id)
        cap = self._guardrails(task.plan.buyer_id).per_order_cap_paise  # the buyer's private ceiling (code only)
        now = self.clock()
        need_id = self.market.create_need(self._local_need(task, line, cap, now))['need_id']
        found = self.market.discovery(need_id)
        with self.db.tx() as c:
            for row in found['rfq_candidates']:
                if row.get('identity'):
                    self._identity_event(c, need_id, row['listing_id'], row['identity'], [])
            for row in found['rejected_sellers']:
                self._identity_event(c, need_id, row['listing_id'], row.get('identity') or {}, row['reasons'])
        window = int(self.env.get(QUOTE_WINDOW_ENV) or DEFAULT_QUOTE_WINDOW)
        try:
            rfq = self.market.start_rfq(need_id, deadline_seconds=window, min_quotes=1)
        except ValueError:
            raise TaskError('no_sellers', 'No verified local seller can take this line') from None
        with self.db.tx() as c:
            event(c, task.task_id, SOURCED_KIND, {'line_id': line_id, 'need_id': need_id, 'rfq_id': rfq['rfq_id']}, now)
            sellers = [r['agent_id'] for r in c.all('SELECT DISTINCT l.agent_id FROM rfq_candidates r JOIN listings l '
                                                    'ON l.listing_id=r.listing_id WHERE r.rfq_id=? ORDER BY l.agent_id',
                                                    (rfq['rfq_id'],))]
        order = {r['agent_id']: i for i, r in reversed(list(enumerate(found['rfq_candidates'])))}  # discovery ranking
        sellers = self._within_reach_cap(task, line_id, rfq['rfq_id'], sorted(sellers, key=lambda a: (order.get(a, 10**9), a)))
        for agent_id in sellers:  # Scout reached this business on the buyer's behalf: billed to the business
            self._meter(task, line_id, 'business_reach', self._seller_customer(agent_id, task.task_id), seller=agent_id)
        self.market.mock_quotes(rfq['rfq_id'])
        wait = (_dt(rfq['deadline']) - self.clock()).total_seconds()
        if wait > 0:
            self.sleep(wait)
        with self.db.tx() as c:
            current = c.one('SELECT * FROM rfqs WHERE rfq_id=?', (rfq['rfq_id'],))
        self._open_if_due(current)
        return self.view(task.task_id)

    def _v2_negotiate(self, task: 'FlowTask', line_id: str, thread: dict) -> None:
        from marketplace.agents.negotiators import GrokBuyerNegotiator
        buyer_id = task.plan.buyer_id
        self._gate(buyer_id, 'consumer_negotiation')  # before any model call
        g = self._guardrails(buyer_id)
        buyer = GrokBuyerNegotiator(self.llm, max_rounds=g.max_negotiation_rounds, max_price=g.per_order_cap_paise)
        desk = self.market.sellers
        if isinstance(desk, GrokSellerDesk):
            desk.last = None
        self.market.negotiate(thread['thread_id'], buyer=buyer)
        seller = desk.last if isinstance(desk, GrokSellerDesk) else None
        self._meter(task, line_id, 'consumer_negotiation', self._customer(buyer_id))
        with self.db.tx() as c:
            event(c, task.task_id, NEGOTIATED_KIND, {'line_id': line_id, 'negotiator': buyer.negotiator,
                                                     'seller_negotiator': getattr(seller, 'negotiator', 'rules')},
                  self.clock())
        # Warnings may embed exception text: only fixed sentences reach the timeline, never the counterparty.
        self._warn(task.task_id, 'negotiator', list(buyer.warnings) + list(getattr(seller, 'warnings', []) or []))

    def _v2_deal_closed(self, task: 'FlowTask', line_id: str, deal: dict) -> None:
        with self.db.tx() as c:
            row = c.one('SELECT agent_id FROM listings WHERE listing_id=?', (deal['listing_id'],))
        # Once per deal: a second confirm finds the metered event and sends nothing; the fixed key dedupes a race at Stripe.
        self._meter(task, line_id, 'deal_closed', self._seller_customer(row['agent_id'], task.task_id) if row else None,
                    key=f"deal:{deal['deal_id']}:closed", deal_id=deal['deal_id'])

    # ----- approval -------------------------------------------------------------------------------
    def _paid(self, task: 'FlowTask') -> set[tuple[str, str]]:
        return {(p['scope'], p['content_hash']) for p in task.all(PAID_KIND) if p['status'] == 'succeeded'}

    def _store_names(self, task: 'FlowTask') -> list[str]:
        quick = self._quick_choice(task)
        online = [n for n in ONLINE_STORES if (c := self._carts(task).get(n)) is not None and c.items]
        return ([quick] if quick else []) + online

    def _categories(self, task: 'FlowTask', name: str, cart: Cart) -> list[Optional[str]]:
        cats = {getattr(self._line_of(task, name, i), 'category', None) for i in cart.items}
        return sorted({c for c in cats if c}) or [None]

    def _merchant(self, scope: str, deal_id: Optional[str] = None) -> str:
        from marketplace.payments.settlement_stripe import PAYEE_NAMES
        if scope.startswith(STORE_SCOPE):
            return PAYEE_NAMES[scope[len(STORE_SCOPE):]]
        with self.db.tx() as c:
            row = c.one('SELECT a.name FROM deals d JOIN listings l ON l.listing_id=d.listing_id '
                        'JOIN agents a ON a.agent_id=l.agent_id WHERE d.deal_id=?', (deal_id,))
        return row['name'] if row else 'Seller'

    def _v2_parts(self, task: 'FlowTask', live: bool = True) -> list[dict]:
        """Every unpaid payable part: store carts (managed lines, read live) and the agreed local deal."""
        parts, paid = [], self._paid(task)
        for name in self._store_names(task):
            cart = self._cart_call(name, task.plan.buyer_id, lambda p: p.view(task.plan.buyer_id)) if live \
                else self._carts(task)[name]
            scope = STORE_SCOPE + name
            if cart.items and (scope, cart.content_hash) not in paid:
                parts.append({'scope': scope, 'provider': name, 'cart': cart, 'total_paise': cart.subtotal_paise,
                              'content_hash': cart.content_hash, 'categories': self._categories(task, name, cart)})
        for line, rec, s in self._local_lines(task):
            d = s['deal']
            if d and d['state'] == 'AGREED' and s['settlement'] == 'NONE':
                parts.append({'scope': CAKE_SCOPE, 'deal_id': d['deal_id'], 'line_id': line.line_id,
                              'total_paise': int(d['amount']), 'content_hash': deal_content_hash(d),
                              'categories': [line.category]})
                break  # one local deal per approval (the cake_deal scope)
        return parts

    def _v2_request_approval(self, task: 'FlowTask') -> dict:
        from marketplace.guardrails import HARD, check
        parts, now = self._v2_parts(task), self.clock()
        if not parts:
            raise TaskError('invalid_state', 'Nothing is ready for approval yet')
        comps = []
        for part in parts:  # A3 evaluate per component, then the existing approval gate
            merchant = self._merchant(part['scope'], part.get('deal_id'))
            with self.db.tx() as c:
                reasons = sorted({r for cat in part['categories'] for r in check(
                    c, task.plan.buyer_id, amount_paise=part['total_paise'], merchant=merchant, category=cat,
                    now=now).reasons if r in HARD})
            if reasons:
                with self.db.tx() as c:
                    event(c, task.task_id, APPROVAL_REFUSED_KIND, {'scope': part['scope'], 'reasons': reasons}, now)
                raise TaskError('over_limits', OVER_LIMITS)
            if part['scope'] == CAKE_SCOPE:
                comp = self.checkout.components(part['deal_id'], None)[0]
                seller = self._merchant(CAKE_SCOPE, part['deal_id'])
                comp['summary'].update({'title': f'{_line_title(task.line(part["line_id"])).capitalize()} from {seller}',
                                        'detail': "Paid to Scout; the seller's payout is recorded as pending"
                                        if self._ledger() else 'Paid to the seller through Scout'})
            else:
                names = [f'{i.title} ×{i.quantity}' for i in part['cart'].items]
                comp = store_component(part['provider'], part['cart'], {
                    'title': f"{STORE_LABELS[part['provider']]} cart",
                    'detail': ', '.join(names[:6]) + (' …' if len(names) > 6 else '')})
            comps.append(comp)
        settings = self.settings(task)
        req = self.approvals.request(task.task_id, settings['approval_mode'], comps, now,
                                     payment_mode=settings['payment_mode'])
        with self.db.tx() as c:
            event(c, task.task_id, APPROVAL_KIND, {'request_id': req['request_id'],
                                                   'escalation_reason': req.get('escalation_reason')}, now)
        return self.view(task.task_id)

    # ----- execute --------------------------------------------------------------------------------
    def _bound_wallet(self, c):
        """The wallet reading and writing inside the caller's transaction (a second tx would deadlock)."""
        from marketplace.payments.settlement_stripe import _BoundDb
        if not hasattr(self.wallet, 'db'):
            return self.wallet
        bound = copy.copy(self.wallet)
        bound.db = _BoundDb(c, self.db)
        return bound

    def _refused(self, task: 'FlowTask', scope: str, reasons: list[str]) -> None:
        with self.db.tx() as c:
            event(c, task.task_id, REFUSED_KIND, {'scope': scope, 'reasons': list(reasons)}, self.clock())

    def _ledger(self) -> bool:
        return getattr(self.wallet, 'payout_mode', 'connect') == 'ledger'

    def _receipt(self, task: 'FlowTask', scope: str, kind: str, payee: str, content_hash: str, payment) -> None:
        from marketplace.payments.payouts import payout_for
        with self.db.tx() as c:
            # Ledger mode: the split recorded with the charge (Scout holds the money; the payee's payout is pending).
            split = payout_for(c, payment.approval_id) if payment.status == 'succeeded' else None
            event(c, task.task_id, PAID_KIND, {
                'scope': scope, 'kind': kind, 'payee': payee, 'content_hash': content_hash,
                'payment_intent_id': payment.payment_intent_id, 'approval_id': payment.approval_id,
                'status': payment.status, 'decline_reason': payment.decline_reason, 'amount_paise': payment.amount_paise,
                'amount_cents': payment.amount_cents, 'fee_cents': payment.fee_cents,
                'currency': getattr(payment, 'currency', 'usd'),
                **({'payout': {k: split[k] for k in ('payee_name', 'gross_paise', 'fee_paise', 'net_paise')}}
                   if split else {})}, self.clock())

    def _v2_execute(self, task: 'FlowTask') -> dict:
        from marketplace.guardrails import GuardrailsRefused, ensure_payable
        if self._latest_request(task) is None:
            raise TaskError('approval_required', 'Request an approval first')
        buyer, now = task.plan.buyer_id, self.clock()
        parts = self._v2_parts(task)
        if not parts:
            raise TaskError('invalid_state', 'Nothing is ready to pay for')
        # 1. Every part must be covered by a live approval for exactly this content and amount, and allowed by the
        #    CURRENT guardrails, before any money moves.
        for part in parts:
            part['approval'] = self.approvals.require(party_id=task.task_id, scope=part['scope'],
                                                      content_hash=part['content_hash'],
                                                      total_paise=part['total_paise'], now=now)
            part['merchant'] = self._merchant(part['scope'], part.get('deal_id'))
            part['human'] = part['approval'].approved_by != POLICY_APPROVER
            try:
                for cat in part['categories']:
                    ensure_payable(self.db, buyer, amount_paise=part['total_paise'], merchant=part['merchant'],
                                   category=cat, now=now, human_approved=part['human'])
            except GuardrailsRefused as refused:
                self._refused(task, part['scope'], refused.reasons)
                raise TaskError('payment_refused', PAYMENT_REFUSED) from None
        # 1b. The wallet must cover every part, checked BEFORE any approval is consumed so the user can top up and
        #     execute again with the same approvals. The authoritative check is the wallet's own, inside each charge.
        self._ensure_wallet_covers(buyer, sum(part['total_paise'] for part in parts))
        # 2. Pay each part; the guardrails are checked again inside the charge's own transaction.
        refused_any = False
        for part in parts:
            ok = self._pay_deal(task, part) if part['scope'] == CAKE_SCOPE else self._pay_store(task, part)
            refused_any = refused_any or not ok
        if refused_any:
            raise TaskError('payment_refused', PAYMENT_REFUSED)
        return self.view(task.task_id)

    def _ensure_wallet_covers(self, buyer: str, total_paise: int) -> None:
        if not getattr(self.wallet, 'enforce_balance', False):
            return
        from marketplace.payments.topup import wallet_balance
        with self.db.tx() as c:
            if total_paise > wallet_balance(c, buyer):
                raise TaskError('insufficient_wallet_balance', INSUFFICIENT_WALLET, 402)

    def _store_wallet_key(self, task: 'FlowTask', part: dict) -> str:
        """Stable wallet key for one store part: the same task, store and cart always reuse one Stripe idempotency
        key (pay:store:...) and one durable pi: record, so a retry after an ambiguous failure re-checks the PI it
        already created instead of charging again. A final decline is the only thing that starts a new key."""
        base = f"store:{task.task_id}:{part['provider']}:{part['content_hash'][:24]}"
        declined = sum(1 for p in task.all(PAID_KIND) if p['scope'] == part['scope']
                       and p['content_hash'] == part['content_hash'] and p['status'] != 'succeeded')
        return f'{base}:{declined}' if declined else base

    def _pay_store(self, task: 'FlowTask', part: dict) -> bool:
        from marketplace.guardrails import GuardrailsRefused, ensure_payable
        from marketplace.payments.settlement_stripe import store_payee
        approval, buyer, now = part['approval'], task.plan.buyer_id, self.clock()
        # The approval is bound to this store's scope, its managed-lines hash and this exact total.
        if approval.scope != part['scope'] or approval.total_paise != part['total_paise'] \
                or approval.content_hash != part['content_hash']:
            raise ApprovalError('approval_mismatch')
        if self._ledger():  # no Connect stand-in: the ledger owes the store provider itself
            account = None
            payee = {'payee': part['provider'], 'payee_kind': 'store',
                     'payee_name': STORE_LABELS.get(part['provider'], part['provider'])}
        else:
            account, payee = store_payee(part['provider'], db=self.db, client=self.stripe), {}
        key = self._store_wallet_key(task, part)
        self.approvals.consume(approval.approval_id, now=now)  # the human approval is still single use
        try:
            with self.db.tx() as c:
                for cat in part['categories']:
                    ensure_payable(self.db, buyer, amount_paise=part['total_paise'], merchant=part['merchant'],
                                   category=cat, now=now, human_approved=part['human'], conn=c)
                payment = self._bound_wallet(c).pay(
                    buyer_id=buyer, approval_id=key, amount_paise=part['total_paise'],
                    merchant=part['merchant'], merchant_account_id=account, fee_bps=self.fee_bps, task_id=task.task_id,
                    **payee)
        except GuardrailsRefused as refused:
            self.approvals.void(approval.approval_id, now=now)
            self._refused(task, part['scope'], refused.reasons)
            return False
        except InsufficientWalletBalance:  # lost a race for the balance: no PI exists; the approval is not voided
            raise TaskError('insufficient_wallet_balance', INSUFFICIENT_WALLET, 402) from None
        except Exception:
            with self.db.tx() as c:
                created = c.one('SELECT object_id FROM stripe_objects WHERE key=?', (f'pi:{key}',))
            if created is None:  # no PaymentIntent exists: nothing can have been charged
                self.approvals.void(approval.approval_id, now=now)
                log.warning('store payment failed before a PaymentIntent existed', exc_info=True)
                raise TaskError('payment_failed', PAYMENT_FAILED, 402) from None
            # A PI exists but its outcome is unknown: never void into a fresh charge. The next approved execute
            # calls the wallet with the same key, which re-reads this PI.
            with self.db.tx() as c:
                event(c, task.task_id, PENDING_KIND, {'scope': part['scope'], 'content_hash': part['content_hash'],
                                                      'payment_intent_id': created['object_id']}, self.clock())
            raise TaskError('payment_pending', PAYMENT_PENDING) from None
        self._receipt(task, part['scope'], 'store', part['merchant'], part['content_hash'], payment)
        if payment.status != 'succeeded':  # a declined approval is final: approve again to retry
            self.approvals.void(approval.approval_id, now=now)
            return True
        # The store step: Scout paid the stand-in; the real store order is never placed. If anything in the store
        # step fails after payment (session lost, cart changed, adapter crash), the payment is refunded.
        try:
            live = self._cart_call(part['provider'], buyer, lambda p: p.view(buyer))
            if live.content_hash != part['content_hash']:
                raise StoreError('unavailable', 'cart changed after payment')
        except Exception as error:
            refunded = self.wallet.refund(payment)
            reason = error.code if isinstance(error, StoreError) else 'store_failed'
            with self.db.tx() as c:
                event(c, task.task_id, REFUND_KIND, {'scope': part['scope'], 'reason': reason,
                                                     'payment_intent_id': refunded.payment_intent_id}, self.clock())
            return True
        with self.db.tx() as c:
            event(c, task.task_id, STORE_ORDER_KIND, {'provider': part['provider'], 'order_placed': False,
                                                      'mode': 'test', 'count': len(part['cart'].items),
                                                      **({'payout': 'pending'} if self._ledger() else {})},
                  self.clock())
        for item in part['cart'].items:
            line = self._line_of(task, part['provider'], item)
            if line is not None:
                self._signal(buyer, 'accepted', item, line)
        if part['provider'] in QUICK_STORES:
            self._clear_unchosen(task, part['provider'])
        return True

    def _clear_unchosen(self, task: 'FlowTask', chosen: str) -> None:
        """After paying the chosen quick store, remove Scout's lines from the other quick store (the user's own
        lines there stay) and persist the now-empty managed map."""
        buyer, carts = task.plan.buyer_id, self._carts(task)
        for name in QUICK_STORES:
            if name == chosen or name not in (self.providers or {}):
                continue
            cart = carts.get(name)
            if cart is None or not cart.items:
                continue
            try:
                cleared = self._cart_call(name, buyer, lambda p: p.set_items(buyer, []))
            except Exception:  # the payment already succeeded; a leftover line is a warning, not a failure
                self._warn(task.task_id, 'cart', ['unchosen store not cleared'])
                continue
            with self.db.tx() as c:
                event(c, task.task_id, CART_KIND, {'provider': name, 'cart': cleared.model_dump(mode='json')},
                      self.clock())

    def _pay_deal(self, task: 'FlowTask', part: dict) -> bool:
        from marketplace.guardrails import GuardrailsRefused
        approval, deal_id = part['approval'], part['deal_id']
        self.guarded.context[deal_id] = {'buyer_id': task.plan.buyer_id, 'human_approved': part['human'],
                                         'total_paise': approval.total_paise, 'content_hash': approval.content_hash,
                                         'category': part['categories'][0]}
        try:
            self.market.hold(deal_id, party_id=task.task_id)  # require + consume, then the guarded charge
        except GuardrailsRefused as refused:
            self._refused(task, CAKE_SCOPE, refused.reasons)
            return False
        except InsufficientWalletBalance:
            raise TaskError('insufficient_wallet_balance', INSUFFICIENT_WALLET, 402) from None
        except Exception as exc:  # Stripe refused or declined: the hold rolled back and voided the approval
            import stripe
            if isinstance(exc, stripe.StripeError) or str(exc).startswith(('Payment declined', 'payment in progress')):
                log.warning('deal payment failed', exc_info=True)
                raise TaskError('payment_failed', PAYMENT_FAILED, 402) from None
            raise
        finally:
            self.guarded.context.pop(deal_id, None)
        from marketplace.core.contracts import AgentPayment
        with self.db.tx() as c:
            row = c.one('SELECT * FROM agent_payments WHERE approval_id=?', (f'deal:{deal_id}',))
        if row:
            payment = AgentPayment(payment_intent_id=row['payment_intent_id'], approval_id=row['approval_id'],
                                   merchant=row['merchant'], merchant_account_id=row['merchant_account_id'],
                                   amount_cents=row['amount_cents'], amount_paise=row['amount_paise'],
                                   fee_cents=row['fee_cents'], status=row['status'],
                                   currency=row.get('currency') or 'usd')
            self._receipt(task, CAKE_SCOPE, 'scout_seller', part['merchant'], part['content_hash'], payment)
        return True

    # ----- view -----------------------------------------------------------------------------------
    def _rate(self) -> 'Decimal':
        from decimal import Decimal
        rate = getattr(self.wallet, 'inr_per_usd', None)
        return Decimal(str(rate if rate is not None else self.env.get('SCOUT_INR_PER_USD') or '85'))

    def _payment_preview(self, scope: str, total: int, deal_id: Optional[str]) -> dict:
        if self._ledger():  # charged in INR on Scout's account; the payee's share is recorded, its payout pending
            from marketplace.payments.payouts import split
            fee, net = split(max(int(total), 0), self.fee_bps)
            store = scope[len(STORE_SCOPE):] if scope.startswith(STORE_SCOPE) else None
            # The store itself is the payee (no sandbox stand-in account exists in ledger mode).
            payee = STORE_LABELS.get(store, store) if store else self._merchant(scope, deal_id)
            return {'kind': 'store' if store else 'scout_seller',
                    'payee': payee, 'currency': 'inr', 'amount_inr_paise': total,
                    'fee_inr_paise': fee, 'payee_net_inr_paise': net, 'payout': 'pending'}
        cents = paise_to_cents(total, self._rate()) if total > 0 else 0
        return {'kind': 'store' if scope.startswith(STORE_SCOPE) else 'scout_seller',
                'payee': self._merchant(scope, deal_id), 'amount_inr_paise': total, 'amount_usd_cents': cents,
                'fee_usd_cents': -(-cents * self.fee_bps // 10000)}

    def _v2_local_view(self, line, rec, s) -> dict:
        first = next((m['offer']['price'] for m in s['messages'] if m['role'] == 'seller' and m['offer']), None)
        deal = s['deal']
        return {'line_id': line.line_id, 'title': line.phrase, 'detail': '', 'status': self._local_status(rec, s),
                'budget_share_paise': 0, 'seller': self._seller(s), 'quote_paise': first,
                'agreed_paise': int(deal['amount']) if deal and deal['state'] in LIVE_DEAL_STATES else None,
                'deal_id': deal['deal_id'] if deal else None,
                'thread_id': s['thread']['thread_id'] if s['thread'] else None}

    def _v2_view(self, task: 'FlowTask') -> dict:
        plan, buyer = task.plan, task.plan.buyer_id
        searched, carts, rejected = self._searched(task), self._carts(task), self._rejected(task)
        quick = self._quick_choice(task)
        locals_ = self._local_lines(task)
        local_lines = [self._v2_local_view(l, r, s) for l, r, s in locals_]

        def pick_view(line, name):
            rec = searched.get((line.line_id, name)) or {}
            return CartItem.model_validate(rec['pick']) if rec.get('pick') else None

        quick_lines, lines = [], []
        for line in plan.lines:
            stores = self._stores_for(line)
            errors = {n: (searched.get((line.line_id, n)) or {}).get('error') for n in stores}
            if line.tier == 'local':
                lv = next(l for l in local_lines if l['line_id'] == line.line_id)
                lines.append({'line_id': line.line_id, 'title': line.phrase, 'tier': 'local', 'provider': 'scout',
                              'reason': f"Negotiated with {lv['seller']['name']}" if lv['seller'] else None,
                              'reconnect': False, 'quantity': line.quantity, 'unit_price_paise': lv['agreed_paise']})
                continue
            name = quick if line.tier == 'quick' and quick else stores[0] if stores else 'scout'
            pick = None if line.line_id in rejected else pick_view(line, name)
            lines.append({'line_id': line.line_id, 'title': line.phrase, 'tier': line.tier, 'provider': name,
                          'reason': pick.reason if pick else None,
                          'reconnect': any(e == 'reconnect_required' for e in errors.values()),
                          'quantity': line.quantity, 'unit_price_paise': pick.unit_price_paise if pick else None})
            if line.tier != 'quick':
                continue
            cart = carts.get(name)
            in_cart = {_item_key(i) for i in (cart.items if cart else [])}
            picks, misses = [], []
            if line.line_id in rejected:
                misses.append({'phrase': line.phrase, 'reason': 'skipped'})
            elif pick is not None:
                alternatives = [{'provider': n, 'title': alt.title, 'unit_price_paise': alt.unit_price_paise}
                                for n in QUICK_STORES if n != name and (alt := pick_view(line, n)) is not None]
                picks.append({'phrase': line.phrase, 'title': pick.title, 'product_variant_id': pick.variant_id or '',
                              'store_product_id': pick.product_id, 'quantity': pick.quantity,
                              'unit_price_paise': pick.unit_price_paise,
                              'in_cart': _item_key(pick) in in_cart, 'provider': name,
                              'reason': pick.reason, 'alternatives': alternatives})
            elif (line.line_id, name) in searched:
                misses.append({'phrase': line.phrase, 'reason': errors.get(name) or 'no_match'})
            planned = sum(p['unit_price_paise'] * p['quantity'] for p in picks) if picks else None
            quick_lines.append({'line_id': line.line_id, 'title': line.phrase, 'optional': False,
                                'budget_share_paise': 0, 'planned_paise': planned, 'within_budget': True,
                                'picks': picks, 'misses': misses,
                                'searched': any((line.line_id, n) in searched for n in stores)})
        online_lines = [{'searched': any((l.line_id, n) in searched for n in ONLINE_STORES)}
                        for l in plan.lines if l.tier == 'ecommerce']
        cart = carts.get(quick) if quick else None
        cart_view = None if cart is None else {
            'provider': quick, 'store_label': STORE_LABELS[quick],
            'items': [{'product_variant_id': i.variant_id or '', 'store_product_id': i.product_id, 'name': i.title,
                       'quantity': i.quantity, 'unit_price_paise': i.unit_price_paise} for i in cart.items],
            'subtotal_paise': cart.subtotal_paise, 'cart_hash': cart.content_hash, 'fees_note': FEES_NOTE,
            'compare': [{'provider': n, 'subtotal_paise': carts[n].subtotal_paise} for n in QUICK_STORES if n in carts],
            'delivery_note': None}
        approval = self._approval_view(task, locals_)
        if approval is not None:  # what Stripe will charge, to whom, with Scout's fee (sandbox)
            deal_id = next((s['deal']['deal_id'] for _, _, s in locals_ if s['deal']), None)
            for comp in approval['components']:
                comp['payment'] = self._payment_preview(comp['scope'], comp['total_paise'], deal_id)
        refunded = {p.get('payment_intent_id') for p in task.all(REFUND_KIND)}
        receipts = [{'kind': p['kind'], 'payment_intent_id': p['payment_intent_id'],
                     'status': 'refunded' if p['payment_intent_id'] in refunded else p['status'],
                     **({'decline_reason': p['decline_reason']} if p.get('decline_reason') else {}),
                     **_split_view(p, p['payment_intent_id'] in refunded),
                     'dashboard_url': dashboard_url(p['payment_intent_id'])} for p in task.all(PAID_KIND)]
        local_paise = sum(int(s['deal']['amount']) for _, _, s in locals_ if s['deal'] and s['deal']['state'] in LIVE_DEAL_STATES)
        quick_paise = cart.subtotal_paise if cart else 0
        online_paise = sum(carts[n].subtotal_paise for n in ONLINE_STORES if n in carts)
        committed = local_paise + quick_paise + online_paise
        guard = step_data(self._profile(buyer), 'guardrails') or {}
        try:  # the buyer's party budget is this task's budget; the monthly cap only when none is set
            total = guard.get('party_budget_paise') or self._guardrails(buyer).monthly_cap_paise
        except TaskError:
            total = 0
        item_cap = guard.get('per_item_cap_paise') or 0
        for l in local_lines + quick_lines:  # "up to" per line: the most any one item may cost
            l['budget_share_paise'] = item_cap
        parts = self._v2_parts(task, live=False)
        negotiated = task.latest(NEGOTIATED_KIND)
        view = {'task_id': task.task_id, 'buyer_id': buyer, 'title': plan.request_text[:60] or 'Task',
                'request_text': task.text, 'created_at': task.created_at,
                'budget': {'total_paise': total, 'committed_paise': committed, 'remaining_paise': total - committed,
                           'by_source': {'local': local_paise, 'quick_commerce': quick_paise, 'ecommerce': online_paise}},
                'settings': self.settings(task),
                'groups': [{'source': 'local', 'lines': local_lines},
                           {'source': 'quick_commerce', 'provider': quick or 'zepto', 'lines': quick_lines,
                            'cart': cart_view},
                           {'source': 'ecommerce', 'lines': [], 'available': any(n in (self.providers or {})
                                                                                   for n in ONLINE_STORES)}],
                'lines': lines,
                'agent': {'planner': plan.planner,
                          'negotiator': None if negotiated is None else
                          'model' if negotiated.get('negotiator') == 'grok' else 'rules'},
                'approval': approval, 'receipts': receipts}
        view['stage'], view['next_actions'] = _stage(local_lines, quick_lines + online_lines, approval, receipts,
                                                     bool(parts))
        return {k: view[k] for k in VIEW_KEYS}


class TaskService(_FlowV2):
    def __init__(self, db, *, clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc), env=None,
                 market: Optional[Marketplace] = None, approvals: Optional[ApprovalService] = None,
                 planner_client=None, seller_verifier=None, zepto=None,
                 sleep: Callable[[float], None] = time.sleep, fake_store: Optional[FakeZeptoStore] = None,
                 llm=None, providers: Optional[dict] = None, wallet=None, settlement=None, meter=None,
                 stripe=None, fee_bps: Optional[int] = None):
        """``zepto(task) -> ZeptoAccess`` overrides Zepto access (tests); otherwise SCOUT_ZEPTO_FAKE=1 uses
        the in-process fake store and anything else the buyer's linked basket account.

        Passing ``providers`` (name -> CartProvider) selects the v2 task flow for new tasks; it then needs
        ``wallet`` (AgentWallet), ``settlement`` (Settlement, e.g. StripeSettlement) and ``meter`` (UsageMeter).
        ``stripe`` is the sandbox client for store payees and seller customers (default: ``wallet.client``)."""
        self.db, self.clock = db, clock
        self.env = os.environ if env is None else env
        self.approvals = approvals or ApprovalService(db, env=self.env)
        self.llm, self.providers, self.wallet, self.meter = llm, providers, wallet, meter
        self.guarded = None
        if providers is not None:
            if wallet is None or settlement is None or meter is None:
                raise ValueError('The task flow needs a wallet, a settlement and a meter')
            self.stripe = stripe if stripe is not None else getattr(wallet, 'client', None)
            self.fee_bps = fee_bps if fee_bps is not None else getattr(settlement, 'fee_bps', DEFAULT_FEE_BPS)
            self.guarded = GuardedSettlement(settlement, db)
            if market is None:
                market = Marketplace(db, clock=clock, approvals=self.approvals, settlement=self.guarded,
                                     seller_verifier=seller_verifier)
                market.sellers = GrokSellerDesk(seller_verifier, llm, db)
        self.market = market or Marketplace(db, clock=clock, approvals=self.approvals,
                                            seller_verifier=seller_verifier)
        self.parties = PartyService(db, clock, planner_client)
        self.checkout = PartyCheckout(self.market, self.approvals, clock)
        self.sleep, self._zepto, self.fake_store = sleep, zepto, fake_store or FakeZeptoStore()
        self._connections = None

    # ----- loading ------------------------------------------------------------------------------
    def _rows(self, c, aggregate_ids) -> list[dict]:
        ids = [a for a in dict.fromkeys(aggregate_ids) if a]
        if not ids:
            return []
        rows = c.all('SELECT event_id,aggregate_id,kind,payload,created_at FROM events WHERE aggregate_id IN ('
                     + ','.join('?' for _ in ids) + ')', tuple(ids))
        for r in rows:
            r['payload'] = loads(r['payload'])
        # created_at is TEXT; sort on parsed instants, not collation order.
        return sorted(rows, key=lambda r: (_dt(r['created_at']), _KIND_ORDER.get(r['kind'], 50)))

    def load(self, task_id: str) -> Task:
        with self.db.tx() as c:
            rows = self._rows(c, [task_id])
        private = next((r for r in reversed(rows) if r['kind'] == PRIVATE_KIND), None)
        if private is None:
            raise LookupError('Task not found')
        created = next((r['created_at'] for r in rows if r['kind'] == PUBLIC_KIND), private['created_at'])
        if private['payload'].get('v') == FLOW_VERSION:
            return FlowTask(TaskPlan.model_validate(private['payload']['plan']), private['payload'].get('text', ''),
                            created, rows)
        return Task(PartyPlan.model_validate(private['payload']['plan']), private['payload'].get('text', ''),
                    created, rows)

    def _profile(self, buyer_id: str) -> dict:
        with self.db.tx() as c:
            row = c.one('SELECT taste_profile FROM buyer_agents WHERE buyer_id=?', (buyer_id,))
        return loads(row['taste_profile']) if row else {}

    # ----- settings -----------------------------------------------------------------------------
    def _real_status(self) -> tuple[bool, str]:
        try:
            resolve_payment_mode('real', self.env)
        except ProviderError as error:
            return False, error.code
        return False, REAL_MODE_DEFERRED  # flag on, but the real-mode payment method is still undecided

    def settings(self, task: Task) -> dict:
        guard = step_data(self._profile(task.plan.buyer_id), 'guardrails') or {}
        saved = task.latest(SETTINGS_KIND) or {}
        mode = saved.get('approval_mode') or guard.get('approval_mode') or 'approve_final'
        _, code = self._real_status()
        return {'approval_mode': mode if mode in MODES else 'approve_final',
                'payment_mode': saved.get('payment_mode') or 'test',
                'real_available': False, 'real_unavailable_reason': REAL_REASONS.get(code, code)}

    def update_settings(self, task_id: str, approval_mode: Optional[str], payment_mode: Optional[str]) -> dict:
        task = self.load(task_id)
        if approval_mode is not None and approval_mode not in MODES:
            raise TaskError('invalid_request', 'Unknown approval mode', 422)
        if payment_mode not in (None, 'test', 'real'):
            raise TaskError('invalid_request', 'payment_mode must be test or real', 422)
        if payment_mode == 'real':
            _, code = self._real_status()
            raise TaskError(code, REAL_REASONS[code])
        current = self.settings(task)
        with self.db.tx() as c:
            event(c, task_id, SETTINGS_KIND, {'approval_mode': approval_mode or current['approval_mode'],
                                              'payment_mode': payment_mode or current['payment_mode']}, self.clock())
        return self.view(task_id)

    # ----- create / list ------------------------------------------------------------------------
    def create(self, buyer_id: str, text: str, origin: Optional[str] = None) -> dict:
        if self.providers is not None:
            return self._v2_create(buyer_id, text, origin)
        plan = self.parties.create(buyer_id, text)
        return self.view(plan.party_id)

    def list(self, buyer_id: str) -> list[dict]:
        with self.db.tx() as c:
            rows = c.all("SELECT aggregate_id FROM events WHERE kind=? AND payload->'plan'->>'buyer_id'=?",
                         (PRIVATE_KIND, buyer_id))
        out = []
        for task_id in dict.fromkeys(r['aggregate_id'] for r in rows):
            view, task = self.view(task_id, live=False), self.load(task_id)
            with self.db.tx() as c:
                times = [r['created_at'] for r in self._rows(c, self._aggregates(c, task))]
            out.append({'task_id': task_id, 'title': view['title'], 'stage': view['stage'],
                        'status_text': _status_text(view), 'progress': _progress(view),
                        'updated_at': max(times, key=_dt) if times else view['created_at']})
        return sorted(out, key=lambda t: _dt(t['updated_at']), reverse=True)

    # ----- local lines --------------------------------------------------------------------------
    def _local_state(self, c, rec: Optional[dict]) -> dict:
        state = {'rfq': None, 'threads': [], 'thread': None, 'messages': [], 'deal': None, 'settlement': 'NONE',
                 'identity': [], 'quote_rejections': []}
        if rec is None:
            return state
        state['rfq'] = c.one('SELECT * FROM rfqs WHERE rfq_id=?', (rec['rfq_id'],))
        state['threads'] = c.all('SELECT * FROM threads WHERE rfq_id=? ORDER BY thread_id', (rec['rfq_id'],))
        for t in state['threads']:
            t['current_offer'] = loads(t['current_offer'])
        deal = c.one('SELECT * FROM deals WHERE need_id=?', (rec['need_id'],))
        state['deal'] = deal
        if deal:
            state['settlement'] = self.market.settlement.status(c, deal['deal_id'])
            state['thread'] = next((t for t in state['threads'] if t['thread_id'] == deal['thread_id']), None)
        else:
            open_ = [t for t in state['threads'] if t['status'] in ('NEGOTIATING', 'EXHAUSTED')]
            state['thread'] = min(open_ or state['threads'], key=lambda t: t['current_offer']['price'], default=None)
        if state['thread']:
            msgs = c.all('SELECT role,text,offer,acceptable,created_at FROM messages WHERE thread_id=?',
                         (state['thread']['thread_id'],))
            for m in msgs:
                m['offer'] = loads(m['offer'])
            state['messages'] = sorted(msgs, key=lambda m: _dt(m['created_at']))
        for r in self._rows(c, [rec['need_id'], rec['rfq_id'], deal['deal_id'] if deal else None]):
            if r['kind'] in IDENTITY_KINDS:
                state['identity'].append(r['payload'])
            elif r['kind'] in ('seller.quote_rejected', 'offer.refused', 'deal.refused'):
                state['quote_rejections'].append(r['payload'])
        return state

    @staticmethod
    def _local_status(rec, s) -> str:
        deal = s['deal']
        if deal:
            if deal['state'] == 'TIMEOUT':
                return 'refunded' if s['settlement'] == 'REFUNDED' else 'planned'
            return {'AGREED': 'agreed', 'HELD': 'held', 'CONFIRMED': 'released', 'RELEASED': 'released',
                    'DISPUTED': 'disputed'}[deal['state']]
        if rec is None or s['rfq'] is None:
            return 'planned'
        if s['rfq']['status'] == 'SEALED':
            return 'sourcing'
        if s['rfq']['status'] == 'OPEN' and s['threads']:
            return 'negotiating'
        return 'planned'  # INCOMPLETE / expired: the line can be sourced again

    def _seller(self, s) -> Optional[dict]:
        listing_id = (s['deal'] or {}).get('listing_id') or (s['thread'] or {}).get('listing_id')
        if not listing_id:
            return None
        with self.db.tx() as c:
            row = c.one('SELECT l.agent_id,a.owner_id FROM listings l JOIN agents a ON a.agent_id=l.agent_id '
                        'WHERE l.listing_id=?', (listing_id,))
        record = SELLERS.get(row['agent_id']) if row else None
        check = next((i for i in s['identity'] if i.get('listing_id') == listing_id), {})
        return {'name': record.name if record else (row or {}).get('agent_id', listing_id),
                'agent_id': (row or {}).get('agent_id'), 'verified': check.get('status') == 'verified'}

    def _local_lines(self, task: Task) -> list[tuple[object, Optional[dict], dict]]:
        sourced = task.sourced()
        out = []
        with self.db.tx() as c:
            for line in task.plan.lines:
                if not _is_local(line):
                    continue
                rec = sourced.get(line.line_id)
                out.append((line, rec, self._local_state(c, rec)))
        return out

    def _local_view(self, line, rec, s) -> dict:
        kind = LOCAL_KINDS.get(line.kind)
        first = next((m['offer']['price'] for m in s['messages'] if m['role'] == 'seller' and m['offer']), None)
        deal = s['deal']
        return {'line_id': line.line_id, 'title': kind.title(line) if kind else line.kind,
                'detail': kind.detail(line) if kind else '', 'status': self._local_status(rec, s),
                'budget_share_paise': line.budget_share_paise, 'seller': self._seller(s), 'quote_paise': first,
                'agreed_paise': int(deal['amount']) if deal and deal['state'] in LIVE_DEAL_STATES else None,
                'deal_id': deal['deal_id'] if deal else None,
                'thread_id': s['thread']['thread_id'] if s['thread'] else None}

    def source(self, task_id: str, line_id: str) -> dict:
        task = self.load(task_id)
        if isinstance(task, FlowTask):
            return self._v2_source(task, line_id)
        line = task.line(line_id)
        kind = LOCAL_KINDS.get(line.kind)
        if line.source_tier != 'p2p' or kind is None:
            raise TaskError('invalid_state', 'This line is not sourced from local sellers')
        rec = task.sourced().get(line_id)
        if rec is not None:
            with self.db.tx() as c:
                s = self._local_state(c, rec)
            if self._local_status(rec, s) != 'planned':
                self._open_if_due(s['rfq'])
                return self.view(task_id)  # already sourcing / negotiating / agreed: idempotent
        guard = step_data(self._profile(task.plan.buyer_id), 'guardrails') or {}
        cap = min(guard.get('per_item_cap_paise') or task.plan.budget_paise, task.plan.budget_paise)
        city = line.constraints.get('city') or task.plan.city
        now = self.clock()
        need = NeedInput(buyer_id=task.plan.buyer_id, city=city, category_path=kind.category, local_only=True,
                         limits=dict(max_amount=cap, allowed_rails=list(kind.rails),
                                     expires_at=max(task.plan.event_at, now + timedelta(hours=1))),
                         **kind.need(task.plan, line))
        need_id = self.market.create_need(need)['need_id']
        found = self.market.discovery(need_id)
        with self.db.tx() as c:  # identity screening, one audit event per seller listing
            for row in found['rfq_candidates']:
                if row.get('identity'):
                    self._identity_event(c, need_id, row['listing_id'], row['identity'], [])
            for row in found['rejected_sellers']:
                self._identity_event(c, need_id, row['listing_id'], row.get('identity') or {}, row['reasons'])
        window = int(self.env.get(QUOTE_WINDOW_ENV) or DEFAULT_QUOTE_WINDOW)
        try:
            rfq = self.market.start_rfq(need_id, deadline_seconds=window, min_quotes=1)
        except ValueError:
            raise TaskError('no_sellers', 'No verified local seller can take this line') from None
        with self.db.tx() as c:
            event(c, task_id, SOURCED_KIND, {'line_id': line_id, 'need_id': need_id, 'rfq_id': rfq['rfq_id']}, now)
        self.market.mock_quotes(rfq['rfq_id'])  # sellers quote from their menus
        wait = (_dt(rfq['deadline']) - self.clock()).total_seconds()
        if wait > 0:
            self.sleep(wait)  # sealed until the deadline; then opened
        with self.db.tx() as c:
            current = c.one('SELECT * FROM rfqs WHERE rfq_id=?', (rfq['rfq_id'],))
        self._open_if_due(current)
        return self.view(task_id)

    def _identity_event(self, c, need_id, listing_id, identity, reasons):
        verified = bool(identity.get('verified'))
        event(c, need_id, 'identity.verified' if verified else 'identity.rejected',
              {'listing_id': listing_id, 'seller_id': identity.get('seller_id'),
               'status': 'verified' if verified else 'rejected', 'mode': identity.get('mode'),
               'reasons': list(identity.get('reasons') or reasons)}, self.clock())

    def _open_if_due(self, rfq):
        if rfq and rfq['status'] == 'SEALED' and self.clock() >= _dt(rfq['deadline']):
            self.market.unseal(rfq['rfq_id'])

    # ----- negotiation --------------------------------------------------------------------------
    def _local(self, task_id: str, line_id: str):
        task = self.load(task_id)
        line = task.line(line_id)
        if not _is_local(line):
            raise TaskError('invalid_state', 'This line is not sourced from local sellers')
        rec = task.sourced().get(line_id)
        with self.db.tx() as c:
            s = self._local_state(c, rec)
        if rec is not None and s['rfq'] is not None and s['rfq']['status'] == 'SEALED':
            self._open_if_due(s['rfq'])
            with self.db.tx() as c:
                s = self._local_state(c, rec)
        return task, line, rec, s

    def negotiation(self, task_id: str, line_id: str) -> dict:
        task, line, rec, s = self._local(task_id, line_id)
        kind = LOCAL_KINDS.get(getattr(line, 'kind', None))
        deal, thread, status = s['deal'], s['thread'], self._local_status(rec, s)
        offers, messages = [], []
        for m in s['messages']:
            if m['role'] == 'buyer' and m['acceptable'] == 0:
                messages.append({'role': 'system', 'text': 'Counter-offer blocked by policy: outside your limits',
                                 'offer_paise': None, 'at': m['created_at'], 'blocked': True, 'link': None})
                continue
            price = m['offer']['price'] if m['offer'] else None
            messages.append({'role': m['role'], 'text': m['text'], 'offer_paise': price, 'at': m['created_at'],
                             'blocked': False, 'link': None})
            if price is not None and m['role'] in ('buyer', 'seller'):
                offers.append({'by': m['role'], 'price_paise': price, 'at': m['created_at'], 'agreed': False})
        if deal and deal['state'] in LIVE_DEAL_STATES and offers:
            offers[-1]['agreed'] = True
        first = next((o['price_paise'] for o in offers if o['by'] == 'seller'), None)
        agreed = int(deal['amount']) if deal and deal['state'] in LIVE_DEAL_STATES else None
        open_thread = thread is not None and deal is None and thread['status'] in ('NEGOTIATING', 'EXHAUSTED')
        from marketplace.autopilot import state as autopilot_state
        if autopilot_state(self.db, task_id) is not None:  # the agents negotiate on their own: read-only transcript
            open_thread = False
        return {'task_id': task_id, 'line_id': line_id, 'title': kind.title(line) if kind else _line_title(line),
                'detail': kind.detail(line) if kind else '', 'status': status,
                'sellers': self._sellers_checked(line, s),
                'first_quote_paise': first, 'agreed_paise': agreed,
                'saved_paise': first - agreed if first is not None and agreed is not None else None,
                'offers': offers, 'messages': messages,
                'can_negotiate': open_thread and thread['status'] == 'NEGOTIATING' and thread['turns'] < 6,
                'can_accept': open_thread, 'deal_id': deal['deal_id'] if deal else None}

    def _sellers_checked(self, line, s) -> list[dict]:
        kind = LOCAL_KINDS.get(getattr(line, 'kind', None))
        chosen = (s['deal'] or {}).get('listing_id') or (s['thread'] or {}).get('listing_id')
        quoted = {t['listing_id'] for t in s['threads']}
        refused = {q['listing_id']: q.get('reasons') or [] for q in s['quote_rejections']}
        out = []
        for i in s['identity']:
            record = SELLERS.get(i.get('seller_id') or '')
            name = record.name if record else i.get('seller_id') or i['listing_id']
            verified = i.get('status') == 'verified'
            if not verified:
                status = 'rejected'
                reason = (i.get('reasons') or ['Seller verification failed'])[0]
            elif i['listing_id'] in refused:
                status, reason = 'rejected', (refused[i['listing_id']] or ['Quote refused'])[0]
            else:
                status = 'chosen' if i['listing_id'] == chosen else 'considered'
                reason = None if status == 'chosen' or i['listing_id'] in quoted else 'No eligible quote'
            checks = (['Verified seller agent'] + (kind.checks(line) if kind else [])) if verified else []
            out.append({'name': name, 'agent_id': i.get('seller_id'),
                        'status': status, 'reason': reason, 'checks': checks, 'verified': verified})
        return sorted(out, key=lambda x: ('chosen', 'considered', 'rejected').index(x['status']))

    def a2a(self, task_id: str, line_id: str) -> dict:
        """The line's agent-to-agent negotiation as A2A agent cards and messages (public values only)."""
        from marketplace.agents.a2a import thread_as_a2a
        task, _, _, s = self._local(task_id, line_id)
        if s['thread'] is None:
            raise LookupError('Negotiation not found')
        buyer_id = task.plan.buyer_id
        with self.db.tx() as c:
            row = c.one('SELECT name FROM buyer_agents WHERE buyer_id=?', (buyer_id,))
        return thread_as_a2a(self.db, s['thread']['thread_id'], buyer_name=f"{row['name'] if row else 'Your'}'s agent",
                             buyer_id=buyer_id)

    def negotiate(self, task_id: str, line_id: str) -> dict:
        task, _, rec, s = self._local(task_id, line_id)
        if s['deal'] is not None or s['thread'] is None:
            raise TaskError('invalid_state', 'There is no open negotiation for this line')
        if isinstance(task, FlowTask):
            self._v2_negotiate(task, line_id, s['thread'])
            return self.negotiation(task_id, line_id)
        self.market.negotiate(s['thread']['thread_id'])
        return self.negotiation(task_id, line_id)

    def accept(self, task_id: str, line_id: str) -> dict:
        _, _, rec, s = self._local(task_id, line_id)
        if s['deal'] is None:
            if s['thread'] is None:
                raise TaskError('invalid_state', 'There is no offer to accept for this line')
            self.market.accept(s['thread']['thread_id'])
        return self.negotiation(task_id, line_id)

    def _deal_for(self, task_id: str, line_id: str) -> dict:
        _, _, _, s = self._local(task_id, line_id)
        if s['deal'] is None:
            raise TaskError('invalid_state', 'This line has no deal yet')
        return s['deal']

    def confirm(self, task_id: str, line_id: str) -> dict:
        deal = self._deal_for(task_id, line_id)
        self.market.confirm(deal['deal_id'])
        task = self.load(task_id)
        if isinstance(task, FlowTask):
            self._v2_deal_closed(task, line_id, deal)
        return self.view(task_id)

    def dispute(self, task_id: str, line_id: str) -> dict:
        deal = self._deal_for(task_id, line_id)
        self.market.dispute(deal['deal_id'])
        task = self.load(task_id)
        if isinstance(task, FlowTask):  # direct charges: a dispute refunds through the wallet
            self.market.resolve(deal['deal_id'], 'refund')
            with self.db.tx() as c:
                row = c.one('SELECT payment_intent_id FROM agent_payments WHERE approval_id=?',
                            (f"deal:{deal['deal_id']}",))
                event(c, task_id, REFUND_KIND, {'scope': CAKE_SCOPE, 'line_id': line_id, 'reason': 'dispute',
                                               'payment_intent_id': row['payment_intent_id'] if row else None},
                      self.clock())
        return self.view(task_id)

    # ----- quick commerce -----------------------------------------------------------------------
    def _basket_connections(self):
        if self._connections is None:
            key, redirect = self.env.get('BASKET_CONNECTION_KEY'), self.env.get('ZEPTO_REDIRECT_URI')
            if not key or not redirect:
                raise TaskError('zepto_not_connected', PROVIDER_MESSAGES['zepto_not_connected'])
            from marketplace.basket_repository import PostgresBasketRepository
            from marketplace.zepto_connection import CART_SCOPES, ZeptoConnections
            self._connections = ZeptoConnections(PostgresBasketRepository(self.db), key, redirect, scopes=CART_SCOPES)
        return self._connections

    def zepto(self, task: Task) -> ZeptoAccess:
        if self._zepto is not None:
            return self._zepto(task)
        if fake_enabled(self.env):
            double = self.fake_store.double(task.plan.buyer_id)
            connections = FakeZeptoConnections(task.plan.city)
            cart = ZeptoCart(connections, transport=double.transport())
            return ZeptoAccess(cart, ZeptoPartyCart(connections, cart=cart, transport=double.transport()),
                               task.plan.buyer_id, STORE_LABEL)
        link = ((self._profile(task.plan.buyer_id).get('onboarding') or {}).get('basket_link') or {})
        if not link.get('owner_id'):
            raise TaskError('zepto_not_connected', PROVIDER_MESSAGES['zepto_not_connected'])
        connections = self._basket_connections()
        cart = ZeptoCart(connections)
        return ZeptoAccess(cart, ZeptoPartyCart(connections, cart=cart), link['owner_id'], 'Zepto')

    @staticmethod
    def _run(coro):
        return asyncio.run(coro)  # routes are sync (threadpool), so no loop is running here

    def _live_cart(self, task: Task, live: bool = True) -> Optional[dict]:
        filled = task.latest(FILLED_KIND)
        if filled is None:
            return None
        if live:
            try:
                access = self.zepto(task)
                return self._run(access.cart.view(access.owner))
            except (ProviderError, TaskError):
                pass
        return {'items': filled['items'], 'subtotal_paise': filled['subtotal_paise']}

    def fill(self, task_id: str, provider: Optional[str] = 'zepto') -> dict:
        task = self.load(task_id)
        if isinstance(task, FlowTask):
            return self._v2_fill(task, provider)
        provider = provider or 'zepto'
        if provider != 'zepto':
            raise TaskError('invalid_request', 'Only Zepto is available for quick commerce', 422)
        task = self.load(task_id)
        skipped = task.skipped()
        lines = []
        for line in zepto_lines(task.plan):
            line['items'] = [i for i in line['items'] if (line['line_id'], i['phrase']) not in skipped]
            if line['items']:
                lines.append(line)
        if not lines:
            raise TaskError('invalid_state', 'There are no quick-commerce lines to fill')
        access = self.zepto(task)
        summary = self._run(access.filler.fill(access.owner, lines))
        public = {'provider': 'zepto', 'store_label': access.store_label, 'cart_hash': summary['cart_hash'],
                  'items': summary['items'], 'subtotal_paise': summary['subtotal_paise'],
                  'lines': [{'line_id': l['line_id'], 'picks': l['picks'], 'misses': l['misses']}
                            for l in summary['lines']]}  # budget shares stay out of events
        with self.db.tx() as c:
            event(c, task_id, FILLED_KIND, public, self.clock())
        return self.view(task_id)

    def set_item(self, task_id: str, product_variant_id: str, store_product_id: str, quantity: int) -> dict:
        task = self.load(task_id)
        if isinstance(task, FlowTask):
            raise TaskError('invalid_state', 'Swap or remove items on this task instead')
        access = self.zepto(task)
        cart = self._run(access.cart.update(access.owner, [dict(product_variant_id=product_variant_id,
                                                                store_product_id=store_product_id,
                                                                quantity=quantity)]))
        self._record_cart(task, access, cart)
        return self.view(task_id)

    def _record_cart(self, task: Task, access: ZeptoAccess, cart: dict):
        """Keep the last known cart beside the last fill (lines unchanged) so views can fall back to it."""
        # v1 (legacy) flow: kept for the legacy tests only. No money moves on this path (v1 has no wallet charge);
        # V1 deployments set SCOUT_TASK_FLOW=v2, which runs the FlowTask path with the bound, single-use approvals.
        filled = task.latest(FILLED_KIND) or {'provider': 'zepto', 'lines': []}
        with self.db.tx() as c:
            event(c, task.plan.party_id, FILLED_KIND,
                  {**filled, 'store_label': access.store_label, 'items': cart['items'],
                   'subtotal_paise': cart['subtotal_paise'], 'cart_hash': cart_hash(cart)}, self.clock())

    def skip(self, task_id: str, line_id: str, phrase: str) -> dict:
        task = self.load(task_id)
        if isinstance(task, FlowTask):
            return self.reject_item(task_id, line_id)
        line = task.line(line_id)
        if line.source_tier != 'quick_commerce' or phrase not in {i.phrase for i in line.items}:
            raise LookupError('Item not found on this line')
        with self.db.tx() as c:
            event(c, task_id, SKIP_KIND, {'line_id': line_id, 'phrase': phrase}, self.clock())
        filled = task.latest(FILLED_KIND)
        pick = next((p for l in (filled or {}).get('lines', []) if l['line_id'] == line_id
                     for p in l['picks'] if p['phrase'] == phrase), None)
        if pick is not None:  # take the skipped pick's quantity back out of the cart
            access = self.zepto(task)
            live = self._run(access.cart.view(access.owner))
            item = next((i for i in live['items'] if (i['product_variant_id'], i['store_product_id'])
                         == (pick['product_variant_id'], pick['store_product_id'])), None)
            if item is not None:
                cart = self._run(access.cart.update(access.owner, [dict(
                    product_variant_id=item['product_variant_id'], store_product_id=item['store_product_id'],
                    quantity=max(0, item['quantity'] - pick['quantity']))]))
                self._record_cart(self.load(task_id), access, cart)
        return self.view(task_id)

    def _quick_lines(self, task: Task, cart: Optional[dict]) -> list[dict]:
        filled = task.latest(FILLED_KIND) or {}
        by_line = {l['line_id']: l for l in filled.get('lines', [])}
        live = {(i['product_variant_id'], i['store_product_id']): i for i in (cart or {}).get('items', [])}
        skipped = task.skipped()
        out = []
        for line in task.plan.lines:
            if line.source_tier != 'quick_commerce':
                continue
            data = by_line.get(line.line_id)
            picks, total = [], 0
            for p in (data or {}).get('picks', []):
                if (line.line_id, p['phrase']) in skipped:
                    continue
                item = live.get((p['product_variant_id'], p['store_product_id']))
                price = item['unit_price_paise'] if item else None
                picks.append({'phrase': p['phrase'], 'title': p['title'], 'product_variant_id': p['product_variant_id'],
                              'store_product_id': p['store_product_id'], 'quantity': p['quantity'],
                              'unit_price_paise': price if item else p.get('unit_price_paise'),
                              'in_cart': item is not None})
                if item is not None:
                    total = None if total is None or price is None else total + price * p['quantity']
            misses = [m for m in (data or {}).get('misses', []) if (line.line_id, m['phrase']) not in skipped]
            misses += [{'phrase': ph, 'reason': 'skipped'} for (lid, ph) in sorted(skipped) if lid == line.line_id]
            planned = total if data is not None else None
            out.append({'line_id': line.line_id, 'title': line.kind.replace('_', ' ').capitalize(),
                        'optional': line.optional, 'budget_share_paise': line.budget_share_paise,
                        'planned_paise': planned,
                        'within_budget': planned is None or planned <= line.budget_share_paise,
                        'picks': picks, 'misses': misses, 'searched': data is not None})
        return out

    def _cart_view(self, task: Task, cart: Optional[dict]) -> Optional[dict]:
        if cart is None:
            return None
        filled = task.latest(FILLED_KIND) or {}
        return {'provider': 'zepto', 'store_label': filled.get('store_label') or 'Zepto',
                'items': [{'product_variant_id': i['product_variant_id'], 'store_product_id': i['store_product_id'],
                           'name': i.get('name') or i['product_variant_id'], 'quantity': i['quantity'],
                           'unit_price_paise': i['unit_price_paise']} for i in cart['items']],
                'subtotal_paise': cart['subtotal_paise'], 'cart_hash': cart_hash(cart), 'fees_note': FEES_NOTE,
                'compare': [], 'delivery_note': _delivery_note(task.plan)}

    # ----- approval / execute -------------------------------------------------------------------
    def _receipted(self, task: Task) -> set[str]:
        return {r['cart_hash'] for r in task.all(RECEIPT_KIND)}

    def _ready(self, task: Task, locals_, cart) -> tuple[Optional[str], Optional[dict]]:
        deal_id = next((s['deal']['deal_id'] for line, _, s in locals_
                        if s['deal'] and s['deal']['state'] == 'AGREED' and s['settlement'] == 'NONE'), None)
        ready_cart = None
        if cart and cart['items'] and cart['subtotal_paise'] is not None \
                and cart_hash(cart) not in self._receipted(task):
            ready_cart = cart
        return deal_id, ready_cart

    def _component_text(self, task: Task, locals_, comp: dict, cart) -> dict:
        if comp['scope'] == ZEPTO_SCOPE:
            names = [f"{i.get('name') or i['product_variant_id']} ×{i['quantity']}" for i in (cart or {}).get('items', [])]
            return {'title': 'Zepto cart', 'detail': ', '.join(names[:6]) + (' …' if len(names) > 6 else '')}
        line, rec, s = next(((l, r, s) for l, r, s in locals_ if s['deal']), (None, None, None))
        seller = self._seller(s) if s else None
        kind = LOCAL_KINDS.get(line.kind) if line else None
        detail = ' · '.join(x for x in (kind.title(line) if kind else '', _slot(line.constraints) if line else '') if x)
        return {'title': f"{line.kind.capitalize() if line else 'Deal'} from {seller['name'] if seller else 'seller'}",
                'detail': detail}

    def request_approval(self, task_id: str) -> dict:
        task = self.load(task_id)
        if isinstance(task, FlowTask):
            return self._v2_request_approval(task)
        locals_ = self._local_lines(task)
        cart = self._live_cart(task)
        deal_id, ready_cart = self._ready(task, locals_, cart)
        if deal_id is None and ready_cart is None:
            raise TaskError('invalid_state', 'Nothing is ready for approval yet')
        self._check_budget(task, locals_, deal_id, ready_cart)
        settings = self.settings(task)
        comps = self.checkout.components(deal_id, ready_cart)
        for comp in comps:  # display text for the approval card (no amounts, names of people or addresses)
            comp['summary'].update(self._component_text(task, locals_, comp, ready_cart))
        req = self.approvals.request(task_id, settings['approval_mode'], comps, self.clock(),
                                     payment_mode=settings['payment_mode'])
        with self.db.tx() as c:
            event(c, task_id, APPROVAL_KIND, {'request_id': req['request_id'],
                                              'escalation_reason': req.get('escalation_reason')}, self.clock())
        return self.view(task_id)

    @staticmethod
    def _spent(task: Task, locals_) -> int:
        """Paise already held/paid for local deals plus every Zepto (dry-run) order of this task."""
        held = sum(int(s['deal']['amount']) for _, _, s in locals_ if s['deal'] and s['deal']['state'] in SPENT_DEAL_STATES)
        return held + sum(int(r.get('subtotal_paise') or 0) for r in task.all(RECEIPT_KIND))

    def _check_budget(self, task: Task, locals_, deal_id: Optional[str], cart: Optional[dict]) -> None:
        """The task budget and per-item cap are hard limits at approval and again at payment, whatever the
        approval mode (the trusted-mode escalation in ApprovalService still applies on top)."""
        deal = next((s['deal'] for _, _, s in locals_ if s['deal'] and s['deal']['deal_id'] == deal_id), None)
        if deal is not None:
            guard = step_data(self._profile(task.plan.buyer_id), 'guardrails') or {}
            if int(deal['amount']) > min(guard.get('per_item_cap_paise') or task.plan.budget_paise, task.plan.budget_paise):
                raise TaskError('over_item_cap', OVER_ITEM_CAP)
        asked = (int(deal['amount']) if deal else 0) + (int(cart['subtotal_paise'] or 0) if cart else 0)
        if self._spent(task, locals_) + asked > task.plan.budget_paise:
            raise TaskError('over_budget', OVER_BUDGET)

    def _latest_request(self, task: Task) -> Optional[dict]:
        return task.latest(APPROVAL_KIND)

    def decide(self, task_id: str, approve: bool) -> dict:
        task = self.load(task_id)
        link = self._latest_request(task)
        if link is None:
            raise TaskError('approval_required', 'Request an approval first')
        if approve:
            self.approvals.approve(link['request_id'], self.clock())
        else:
            self.approvals.reject(link['request_id'], self.clock())
        return self.view(task_id)

    def execute(self, task_id: str) -> dict:
        task = self.load(task_id)
        if self.settings(task)['payment_mode'] != 'test':  # never stored today; defensive
            _, code = self._real_status()
            raise TaskError(code, REAL_REASONS[code])
        if isinstance(task, FlowTask):
            return self._v2_execute(task)
        locals_ = self._local_lines(task)
        access = self.zepto(task) if task.latest(FILLED_KIND) else None
        cart = self._run(access.cart.view(access.owner)) if access else None
        deal_id, ready_cart = self._ready(task, locals_, cart)
        now = self.clock()
        # One approval covers every part: if a part of the current approval is gone (cart emptied in the
        # Zepto app, deal cancelled), nothing runs and the buyer is asked again.
        request_id = (self._latest_request(task) or {}).get('request_id')
        for scope, ready in ((ZEPTO_SCOPE, ready_cart), (CAKE_SCOPE, deal_id)):
            live = self.approvals.live(task_id, scope, now) if ready is None and request_id else None
            if live is not None and live.request_id == request_id:
                self.approvals.invalidate(task_id, scope, now)
        if deal_id is None and ready_cart is None:
            raise TaskError('invalid_state', 'Nothing is ready to pay for')
        self._check_budget(task, locals_, deal_id, ready_cart)
        try:
            out = self._run(self.checkout.execute(task_id, deal_id, access.cart if ready_cart else None,
                                                  access.owner if access else None))
        except (ProviderError, ApprovalError) as error:
            # Approvals are checked before anything moves; only a Zepto change or session loss between the
            # cake hold and the Zepto step lands here with the hold done. Say so, never as an order.
            if deal_id is not None and self.market.deal(deal_id)['settlement_status'] == 'HELD':
                with self.db.tx() as c:
                    event(c, task_id, PARTIAL_KIND, {'code': getattr(error, 'code', 'provider_error'),
                                                     'cake_held': True, 'zepto_order_placed': False}, self.clock())
            raise
        if out['zepto'] is not None:
            r = out['zepto']
            with self.db.tx() as c:
                event(c, task_id, RECEIPT_KIND, {'provider': 'zepto', 'mode': r['mode'], 'status': 'dry_run',
                                                 'order_placed': r['order_placed'], 'amount': r['subtotal_paise'],
                                                 'subtotal_paise': r['subtotal_paise'], 'currency': 'INR',
                                                 'cart_hash': r['cart_hash'], 'approval_id': r['approval_id'],
                                                 'count': len(r['items']), 'notice': r['notice']}, self.clock())
        return self.view(task_id)

    def _approval_view(self, task: Task, locals_) -> Optional[dict]:
        link = self._latest_request(task)
        if link is None:
            return None
        req = self.approvals.get(link['request_id'], self.clock())
        status = req['status']
        grants = [a['status'] for a in req['approvals']]
        if status == 'approved' and grants and all(g == 'consumed' for g in grants):
            status = 'used'
        elif status == 'approved' and 'expired' in grants:  # content changed or timed out: approve again
            status = 'expired'
        comps = []
        for comp in req['components']:
            summary = comp.get('summary') or {}
            comps.append({'scope': comp['scope'], 'title': summary.get('title', comp['scope']),
                          'detail': summary.get('detail', ''), 'total_paise': comp['total_paise']})
        budget = getattr(task.plan, 'budget_paise', None)
        return {'request_id': req['request_id'], 'status': status, 'mode': req['mode'],
                'payment_mode': req['payment_mode'], 'components': comps, 'total_paise': req['total_paise'],
                'budget_remaining_after_paise': None if budget is None else budget - req['total_paise'],
                'expires_at': req['expires_at'], 'escalated': bool(req.get('escalated')),
                'escalation_reason': link.get('escalation_reason')}

    # ----- view ---------------------------------------------------------------------------------
    def view(self, task_id: str, live: bool = True) -> dict:
        task = self.load(task_id)
        if isinstance(task, FlowTask):
            from marketplace.autopilot import attach
            return attach(self, self._v2_view(task))
        locals_ = self._local_lines(task)
        local_lines = [self._local_view(l, r, s) for l, r, s in locals_]
        cart = self._live_cart(task, live)
        quick_lines = self._quick_lines(task, cart)
        approval = self._approval_view(task, locals_)
        receipts = [{'provider': 'zepto', 'mode': r['mode'], 'order_placed': r['order_placed'],
                     'subtotal_paise': r['subtotal_paise'], 'notice': r['notice']} for r in task.all(RECEIPT_KIND)]
        local_paise = sum(int(s['deal']['amount']) for _, _, s in locals_
                          if s['deal'] and s['deal']['state'] in LIVE_DEAL_STATES)
        quick_paise = (cart or {}).get('subtotal_paise') or 0
        committed = local_paise + quick_paise
        deal_id, ready_cart = self._ready(task, locals_, cart)
        view = {'task_id': task_id, 'buyer_id': task.plan.buyer_id, 'title': _title(task.plan),
                'request_text': task.text, 'created_at': task.created_at,
                'budget': {'total_paise': task.plan.budget_paise, 'committed_paise': committed,
                           'remaining_paise': task.plan.budget_paise - committed,
                           'by_source': {'local': local_paise, 'quick_commerce': quick_paise, 'ecommerce': 0}},
                'settings': self.settings(task),
                'groups': [{'source': 'local', 'lines': local_lines},
                           {'source': 'quick_commerce', 'provider': 'zepto', 'lines': quick_lines,
                            'cart': self._cart_view(task, cart)},
                           {'source': 'ecommerce', 'lines': [], 'available': False}],
                'approval': approval, 'receipts': receipts}
        view['stage'], view['next_actions'] = _stage(local_lines, quick_lines, approval, receipts,
                                                     deal_id is not None or ready_cart is not None)
        # The flat ``lines`` list and ``agent`` badge the UI reads beside ``groups`` (TaskView, F1).
        view['lines'] = [{'line_id': l['line_id'], 'title': l['title'], 'tier': 'local', 'provider': 'scout'}
                         for l in local_lines] + \
                        [{'line_id': l['line_id'], 'title': l['title'], 'tier': 'quick', 'provider': 'zepto'}
                         for l in quick_lines]
        view['agent'] = {'planner': task.plan.planner, 'negotiator': 'rules'}
        return {k: view[k] for k in VIEW_KEYS}

    # ----- timeline -----------------------------------------------------------------------------
    def _aggregates(self, c, task: Task) -> list[str]:
        ids = [task.task_id]
        for rec in task.sourced().values():
            ids += [rec['need_id'], rec['rfq_id']]
            ids += [t['thread_id'] for t in c.all('SELECT thread_id FROM threads WHERE rfq_id=?', (rec['rfq_id'],))]
            ids += [d['deal_id'] for d in c.all('SELECT deal_id FROM deals WHERE need_id=?', (rec['need_id'],))]
        for link in task.all(APPROVAL_KIND):
            ids.append(link['request_id'])
        ids += [r['aggregate_id'] for r in c.all("SELECT aggregate_id FROM events WHERE kind='approval.granted' "
                                                 "AND payload->>'party_id'=?", (task.task_id,))]
        return ids

    def timeline(self, task_id: str) -> dict:
        task = self.load(task_id)
        with self.db.tx() as c:
            rows = self._rows(c, self._aggregates(c, task))
            deals = {d['deal_id']: d for rec in task.sourced().values()
                     for d in c.all('SELECT * FROM deals WHERE need_id=?', (rec['need_id'],))}
            listings = {r['listing_id']: r['agent_id'] for r in c.all('SELECT listing_id,agent_id FROM listings WHERE '
                                                                       'listing_id IN (SELECT listing_id FROM deals '
                                                                       'UNION SELECT listing_id FROM threads)')}
        ctx = {'plan': task.plan, 'deals': deals, 'listings': listings,
               'ledger': getattr(self, 'wallet', None) is not None and self._ledger()}
        events = []
        for r in rows:
            mapped = _describe(r, ctx)
            if mapped is None:
                continue
            title, detail, tone, category, links = mapped
            events.append({'event_id': r['event_id'], 'at': r['created_at'], 'kind': r['kind'], 'title': title,
                           'detail': detail, 'tone': tone, 'category': category, 'links': links})
        money = {'in_escrow_paise': 0, 'paid_out_paise': 0, 'refunded_paise': 0, 'line_id': None}
        done: dict[str, set] = {}
        for r in rows:
            if r['kind'].startswith('settlement.'):
                done.setdefault(r['aggregate_id'], set()).add(r['kind'])
        line_of_need = {rec['need_id']: line_id for line_id, rec in task.sourced().items()}
        for deal_id, kinds in done.items():
            amount = int(deals[deal_id]['amount']) if deal_id in deals else 0
            if 'settlement.refund' in kinds:
                money['refunded_paise'] += amount
            elif 'settlement.release' in kinds:
                money['paid_out_paise'] += amount
            elif 'settlement.hold' in kinds:
                money['in_escrow_paise'] += amount
                if deal_id in deals:
                    money['line_id'] = money['line_id'] or line_of_need.get(deals[deal_id]['need_id'])
        return {'task_id': task_id, 'events': events, 'money': money}


# ----- pure helpers ------------------------------------------------------------------------------
_KIND_ORDER = {'plan.created': 0, 'party.private': 1, 'need.created': 2, 'identity.verified': 3,
               'identity.rejected': 3, 'rfq.sealed': 4, 'seller.quote_rejected': 5,
               'rfq.unsealed': 6, 'policy.probe': 7, 'negotiation.turn': 8, 'deal.agreed': 9,
               'approval.requested': 10, 'task.approval_requested': 11, 'approval.granted': 12,
               'approval.approved': 13, 'approval.rejected': 13, 'approval.expired': 14, 'approval.consumed': 15,
               'policy.cap_refused': 16, 'settlement.hold': 16, 'zepto.receipt': 17, 'deal.confirmed': 18, 'settlement.release': 19,
               'deal.disputed': 18, 'dispute.resolved': 19, 'settlement.refund': 20, 'offer.refused': 9,
               'deal.refused': 16, PARTIAL_KIND: 17}


def _title(plan: PartyPlan) -> str:
    base = {'birthday': 'birthday party', 'anniversary': 'anniversary', 'party': 'party'}[plan.occasion]
    return f"{plan.honoree}'s {base}" if plan.honoree else base[0].upper() + base[1:]


def _delivery_note(plan: PartyPlan) -> Optional[str]:
    """City and time only; never a street address."""
    line = next((l for l in plan.lines if l.source_tier == 'quick_commerce' and l.constraints.get('deliver_by')), None)
    if line is None:
        return None
    at = datetime.fromisoformat(line.constraints['deliver_by'])
    hour = at.strftime('%I:%M %p').lstrip('0').replace(':00', '').lower()
    return f"Delivered before {hour} {at.strftime('%A')} · {line.constraints.get('city') or plan.city}"


def _stage(local_lines, quick_lines, approval, receipts, ready: bool) -> tuple[str, list[str]]:
    actions = []
    if any(l['status'] == 'planned' for l in local_lines):
        actions.append('source_local')
    if quick_lines and not any(l['searched'] for l in quick_lines):
        actions.append('fill_cart')
    pending = approval is not None and approval['status'] == 'pending'
    approved = approval is not None and approval['status'] == 'approved'
    if pending:
        actions.append('approve')
    elif approved and ready:
        actions.append('execute')
    elif ready:
        actions.append('request_approval')
    if any(l['status'] == 'held' for l in local_lines):
        actions += ['confirm_delivery', 'dispute']
    local_done = all(l['status'] in ('released', 'refunded') for l in local_lines)
    executed = bool(receipts) or any(l['status'] in ('held', 'released', 'disputed', 'refunded') for l in local_lines)
    if executed and not ready and local_done and not pending:
        stage = 'done'
    elif executed and not ready:
        stage = 'deliver'
    elif approved and ready:
        stage = 'pay'
    elif ready and not any(a in actions for a in ('source_local', 'fill_cart')) or pending:
        stage = 'approve'
    elif any(l['status'] != 'planned' for l in local_lines) or any(l['searched'] for l in quick_lines) or ready:
        stage = 'source'
    else:
        stage = 'plan'
    return stage, actions


def _status_text(view: dict) -> str:
    local = view['groups'][0]['lines']
    quick = view['groups'][1]['lines']
    total = len(local) + len(quick)
    ready = sum(l['status'] != 'planned' and l['status'] not in ('sourcing', 'negotiating') for l in local) \
        + sum(l['searched'] for l in quick)
    return {'plan': f'Planned · {total} lines', 'source': f'Sourcing · {ready}/{total} lines ready',
            'approve': 'Waiting for your approval', 'pay': 'Approved · ready to pay',
            'deliver': 'Waiting for delivery', 'done': 'Done'}[view['stage']]


def _progress(view: dict) -> float:
    return {'plan': 0.1, 'source': 0.4, 'approve': 0.7, 'pay': 0.8, 'deliver': 0.9, 'done': 1.0}[view['stage']]


def _describe(r: dict, ctx: dict):
    """(title, detail, tone, category, links) for one event, or None to leave it off the timeline."""
    kind, p = r['kind'], r['payload']
    deal = ctx['deals'].get(r['aggregate_id'])
    amount = _rupees(int(deal['amount'])) if deal else _rupees(p.get('amount'))
    seller = lambda listing_id: (SELLERS.get(ctx['listings'].get(listing_id, '')) or None)  # noqa: E731
    name = lambda listing_id: seller(listing_id).name if seller(listing_id) else (listing_id or 'Seller')  # noqa: E731
    if kind == 'plan.created':
        local = sum(l['source_tier'] == 'p2p' for l in p.get('lines', []))
        quick = sum(l['source_tier'] == 'quick_commerce' for l in p.get('lines', []))
        return 'Plan made', f'{local} from local sellers, {quick} from quick commerce', 'ok', 'step', []
    if kind == SETTINGS_KIND:
        return 'Settings changed', f"{p['approval_mode'].replace('_', ' ')} · {p['payment_mode']} mode", 'ok', 'step', []
    if kind == FILLED_KIND:
        if not p.get('lines'):
            return 'Cart updated', f"{len(p['items'])} items · {_rupees(p.get('subtotal_paise'))}", 'ok', 'step', []
        misses = sum(len(l['misses']) for l in p['lines'])
        return ('Quick-commerce cart filled', f"{len(p['items'])} items · {_rupees(p.get('subtotal_paise'))}"
                + (f' · {misses} not found' if misses else ''), 'ok', 'step', [])
    if kind == SKIP_KIND:
        return f"Skipped {p['phrase']}", 'Removed from the cart plan', 'ok', 'step', []
    if kind in IDENTITY_KINDS:
        who = SELLERS[p['seller_id']].name if p.get('seller_id') in SELLERS else p.get('listing_id')
        if kind == 'identity.verified':
            return f'{who} verified', 'Active in the seller registry', 'ok', 'check', []
        reason = (p.get('reasons') or ['Seller verification failed'])[0]
        return f'{who} rejected', reason, 'refused', 'check', []
    if kind == 'need.created':
        return 'Looking for local sellers', str(p.get('category', '')), 'ok', 'step', []
    if kind == 'rfq.sealed':
        return f"Asked {p.get('sellers')} seller(s) for sealed quotes", 'Quotes stay sealed until the deadline', \
            'pending', 'step', []
    if kind == 'seller.quote_rejected':
        return f"{name(p.get('listing_id'))} could not quote", (p.get('reasons') or [''])[0], 'refused', 'check', []
    if kind == 'rfq.unsealed':
        return 'Quotes opened', f"{p.get('eligible_quotes')} eligible quote(s)", 'ok', 'step', []
    if kind == 'negotiation.turn':
        if not p.get('acceptable'):
            return 'Counter-offer blocked by policy', 'Outside your limits · nothing was sent', 'refused', 'check', []
        if p.get('seller_action') == 'accept':
            return f"Round {p['turn']}: seller accepted {_rupees(p.get('price'))}", '', 'ok', 'step', []
        if p.get('seller_action'):
            return f"Round {p['turn']}: seller countered {_rupees(p.get('price'))}", '', 'ok', 'step', []
        return f"Round {p['turn']}", '', 'ok', 'step', []
    if kind == 'offer.refused':
        return f"{name(p.get('listing_id'))} offer refused", (p.get('reasons') or ['Refused'])[0] + \
            ' · nothing was agreed or paid', 'refused', 'check', []
    if kind == 'deal.refused':
        return 'Payment stopped', (p.get('reasons') or ['Refused'])[0] + ' · deal cancelled, nothing was paid', \
            'refused', 'check', []
    if kind == PARTIAL_KIND:
        return 'Zepto step stopped', STOP_MESSAGES.get(p.get('code'), PROVIDER_MESSAGES.get(
            p.get('code'), 'Zepto could not complete this step')) + ' · the cake hold stands, no Zepto order was placed', \
            'refused', 'check', []
    if kind == 'deal.agreed':
        return f'Deal agreed at {amount}', f"with {name(p.get('listing_id'))}", 'ok', 'step', []
    if kind == 'approval.requested':
        return (f"Approval requested · {_rupees(p.get('total_paise'))}",
                f"{len(p.get('components', []))} component(s) · {p.get('mode', '').replace('_', ' ')}"
                + (' · needs you' if p.get('escalated') else ''), 'pending', 'check', [])
    if kind == 'approval.approved':
        who = 'Approved by your limits' if p.get('approved_by') == 'policy' else 'You approved'
        return f"{who} {_rupees(p.get('amount'))}", f"{p.get('count')} component(s)", 'ok', 'check', []
    if kind == 'approval.rejected':
        return 'You rejected the approval', 'Nothing was paid', 'refused', 'check', []
    if kind == 'approval.expired':
        reason = {'content_changed': 'The cart or deal changed after approval', 'ttl': 'Approval timed out',
                  'superseded': 'Replaced by a newer approval',
                  'payment_failed': 'The payment did not go through; approve again'}.get(p.get('reason'), 'Approval expired')
        return 'Approval no longer valid', reason, 'refused', 'check', []
    if kind == 'policy.cap_refused':
        return 'Over-cap charge refused', 'The charge was above the approved amount; nothing moved', 'refused', 'check', []
    if kind == 'settlement.hold':
        links = [{'label': 'Stripe payment', 'url': dashboard_url(p['payment_intent_id'])}] \
            if p.get('payment_intent_id') else []
        return f'{amount} held in escrow', 'waiting for delivery' + (' · test ledger' if p.get('test_mode') else ''), \
            'held', 'money', links
    if kind == PLANNED_KIND:
        tiers = [l['tier'] for l in p.get('lines', [])]
        return 'Plan made', (f"{tiers.count('local')} local, {tiers.count('quick')} quick commerce, "
                             f"{tiers.count('ecommerce')} online · {p.get('planner')} planner"), 'ok', 'step', []
    if kind == CART_KIND:
        cart = p.get('cart') or {}
        return (f"{STORE_LABELS.get(p.get('provider'), 'Store')} cart filled",
                f"{len(cart.get('items', []))} items · {_rupees(cart.get('subtotal_paise'))}"
                + (f" · {len(cart['missing'])} not carted" if cart.get('missing') else ''), 'ok', 'step', [])
    if kind == SEARCHED_KIND:
        if p.get('error') == 'reconnect_required':
            return f"Reconnect {STORE_LABELS.get(p.get('provider'), 'the store')}", 'Your store session expired', \
                'refused', 'check', []
        return None
    if kind == CHOICE_KIND:
        return f"Buying quick commerce from {STORE_LABELS.get(p.get('provider'), 'the store')}", '', 'ok', 'step', []
    if kind == WARNING_KIND:
        return 'Agent note', str(p.get('text', '')), 'pending', 'check', []
    if kind == APPROVAL_REFUSED_KIND:
        return 'Approval refused', 'Outside your limits: ' + ', '.join(REASON_TEXT.get(r, r) for r in p.get('reasons', [])), \
            'refused', 'check', []
    if kind == REFUSED_KIND:
        return 'Payment refused', ', '.join(REASON_TEXT.get(r, r) for r in p.get('reasons', [])).capitalize() \
            + ' · nothing was charged', 'refused', 'check', []
    if kind == PAID_KIND:
        link = [{'label': 'Stripe payment (sandbox)', 'url': dashboard_url(p['payment_intent_id'])}]
        fee = f" · Scout fee ${p.get('fee_cents', 0) / 100:.2f}" if p.get('fee_cents') else ''
        if p.get('status') != 'succeeded':
            return f"Payment to {p.get('payee')} declined", str(p.get('decline_reason') or p.get('status')), \
                'refused', 'money', link
        if p.get('payout'):  # ledger mode: Scout was paid; the payee's payout is only recorded (pending)
            return (f"{_rupees(p.get('amount_paise'))} paid to Scout", ledger_summary(p['payout']), 'ok', 'money', link)
        if p.get('currency') == 'inr':  # an INR platform charge without a recorded split: rupees, never dollars
            return (f"{_rupees(p.get('amount_paise'))} paid to Scout",
                    f"Stripe sandbox · {_rupees(p.get('amount_cents'))} · {p.get('payee')}'s payout pending",
                    'ok', 'money', link)
        return (f"{_rupees(p.get('amount_paise'))} paid to {p.get('payee')}",
                f"Stripe sandbox · ${p.get('amount_cents', 0) / 100:.2f}{fee}", 'ok', 'money', link)
    if kind == PENDING_KIND:
        link = [{'label': 'Stripe payment (sandbox)', 'url': dashboard_url(p['payment_intent_id'])}]
        return 'Payment being confirmed', 'Approve again to retry; the same payment is re-checked, never repeated', \
            'pending', 'money', link
    if kind == REFUND_KIND:
        link = [{'label': 'Stripe payment (sandbox)', 'url': dashboard_url(p['payment_intent_id'])}] \
            if p.get('payment_intent_id') else []
        return 'Payment refunded', {'dispute': 'Delivery disputed'}.get(p.get('reason'), 'The store step failed'), \
            'ok', 'money', link
    if kind == STORE_ORDER_KIND:
        if p.get('payout') == 'pending' or ctx.get('ledger'):  # ledger mode: Scout holds the store's share
            return (f"{STORE_LABELS.get(p.get('provider'), 'Store')} order not placed (sandbox)",
                    "Store share recorded · payout pending; no real order was placed", 'pending', 'step', [])
        return (f"{STORE_LABELS.get(p.get('provider'), 'Store')} order not placed (sandbox)",
                "Scout paid the store's sandbox stand-in; no real order was placed", 'pending', 'step', [])
    if kind == 'settlement.release':
        if p.get('payout') == 'pending':  # ledger mode: no money reaches the seller yet
            return 'Delivery confirmed', "Seller's earnings recorded · payout pending", 'ok', 'money', []
        return f'{amount} paid to the seller', 'Escrow released', 'ok', 'money', []
    if kind == 'settlement.refund':
        return f'{amount} refunded', 'Escrow returned to you', 'ok', 'money', []
    if kind == 'deal.confirmed':
        if ctx.get('ledger'):  # ledger mode: nothing is released to the seller; the earnings are recorded
            return 'Delivery confirmed', "Recording the seller's earnings · payout pending", 'ok', 'step', []
        return 'Delivery confirmed', 'Releasing escrow to the seller', 'ok', 'step', []
    if kind == 'deal.disputed':
        return 'Delivery disputed', 'Money stays in escrow', 'held', 'check', []
    if kind == 'dispute.resolved':
        return 'Dispute resolved', str(p.get('action', '')), 'ok', 'step', []
    if kind == 'deal.timeout':
        return 'Deal timed out', 'Any held money was refunded', 'refused', 'step', []
    if kind == RECEIPT_KIND:
        placed = 'order placed' if p.get('order_placed') else 'order not placed'
        return 'Zepto order — dry run' if not p.get('order_placed') else 'Zepto order placed', \
            f"{p.get('mode', 'test').capitalize()} mode · {placed} · {_rupees(p.get('subtotal_paise'))}", \
            'pending', 'step', []
    return None  # private, internal or bookkeeping events (party.private, policy.probe, grants)
