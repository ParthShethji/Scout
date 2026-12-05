"""Task workspace service (Day 4): one generic view over a planned task and everything bought for it.

A task is anything the planner turned into lines; today ``marketplace.party_planner`` makes it and
``task_id`` is the planner's ``party_id``. Lines are grouped by source:

  local           P2P sellers: discovery (identity screening) -> RFQ with (paid) sealed quotes ->
                  quotes opened -> negotiation -> deal -> escrow hold under one approval.
  quick_commerce  Zepto: planner lines filled into the buyer's cart (or the in-process fake store
                  when SCOUT_ZEPTO_FAKE=1) -> test-mode dry-run receipt under the same approval.
  ecommerce       not available yet (always empty).

State is append-only in ``events`` (no schema change). Task-level events are never HCS-mirrored
(``task.`` is not a mirrored prefix) and carry no budget, caps, floors or contact details:

  task.settings            aggregate=task   approval_mode, payment_mode (always test today)
  task.line_sourced        aggregate=task   line_id, need_id, rfq_id
  task.cart_filled         aggregate=task   fill summary without budget shares
  task.cart_line_skipped   aggregate=task   line_id, phrase
  task.approval_requested  aggregate=task   request_id, escalation_reason (owner-only display)
  identity.verified|rejected aggregate=need seller identity screening result (mirrored: public fields only)
  zepto.receipt            aggregate=task   dry-run receipt (mirrored: public fields only)
  task.execute_partial     aggregate=task   the cake hold went through but the Zepto step stopped (code only)

Budget, shares, caps and remaining amounts appear only in owner responses built here.
"""
from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from commerce.discovery.providers import ProviderError
from marketplace.approvals import MODES, ApprovalError, ApprovalService
from marketplace.db import event, loads
from marketplace.hcs_mirror import delivery_status
from marketplace.models import NeedInput
from marketplace.onboarding import step_data
from marketplace.onchain.escrow_config import HASHSCAN
from marketplace.party_api import PRIVATE_KIND, PUBLIC_KIND, PartyService
from marketplace.party_checkout import CAKE_SCOPE, PartyCheckout, zepto_lines
from marketplace.party_planner import PartyPlan
from marketplace.sellers import SELLERS
from marketplace.sellers.seed import CAKE_CATEGORY
from marketplace.service import Marketplace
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
DEFAULT_QUOTE_WINDOW = 2  # seconds the sealed RFQ stays open; simulated sellers quote at once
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
STOP_MESSAGES = {'approval_mismatch': 'The cart changed after you approved it; approve again',
                 'approval_expired': 'The approval expired; approve again',
                 'approval_required': 'The cart needs an approval', 'approval_consumed': 'The approval was already used'}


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


class TaskService:
    def __init__(self, db, *, clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc), env=None,
                 market: Optional[Marketplace] = None, approvals: Optional[ApprovalService] = None,
                 planner_client=None, seller_verifier=None, quote_fetcher=None, zepto=None,
                 sleep: Callable[[float], None] = time.sleep, fake_store: Optional[FakeZeptoStore] = None):
        """``zepto(task) -> ZeptoAccess`` overrides Zepto access (tests); otherwise SCOUT_ZEPTO_FAKE=1 uses
        the in-process fake store and anything else the buyer's linked basket account."""
        self.db, self.clock = db, clock
        self.env = os.environ if env is None else env
        self.approvals = approvals or ApprovalService(db, env=self.env)
        self.market = market or Marketplace(db, clock=clock, approvals=self.approvals,
                                            seller_verifier=seller_verifier, quote_fetcher=quote_fetcher)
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
    def create(self, buyer_id: str, text: str) -> dict:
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
                 'identity': [], 'quote_rejections': [], 'quote_fees': []}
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
            elif r['kind'] == 'quote.paid':
                state['quote_fees'].append(r['payload'])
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
        agent = check.get('agent_id', record.agent_id if record else None)
        return {'name': record.name if record else (row or {}).get('agent_id', listing_id),
                'agent_id': None if agent is None else str(agent), 'verified': check.get('status') == 'verified',
                'registration_url': check.get('hashscan_url')}

    def usdc_units(self, paise: Optional[int]) -> Optional[int]:
        """INR -> USDC via the Hedera settlement's conversion (SCOUT_INR_PER_USDC); None when not configured."""
        if not paise:
            return None
        try:
            from marketplace.onchain.settlement_hedera import UsdcConversion
            return UsdcConversion.from_env(self.env).convert(int(paise))['usdc_units']
        except Exception:
            return None

    def _deal_usdc(self, c, deal) -> Optional[int]:
        if deal is None:
            return None
        for r in self._rows(c, [deal['deal_id']]):
            if r['kind'].startswith('settlement.') and isinstance(r['payload'].get('usdc_units'), int):
                return r['payload']['usdc_units']
        return self.usdc_units(deal['amount'])

    def _local_lines(self, task: Task) -> list[tuple[object, Optional[dict], dict]]:
        sourced = task.sourced()
        out = []
        with self.db.tx() as c:
            for line in task.plan.lines:
                if line.source_tier != 'p2p':
                    continue
                rec = sourced.get(line.line_id)
                out.append((line, rec, self._local_state(c, rec)))
        return out

    def _local_view(self, line, rec, s) -> dict:
        kind = LOCAL_KINDS.get(line.kind)
        first = next((m['offer']['price'] for m in s['messages'] if m['role'] == 'seller' and m['offer']), None)
        deal = s['deal']
        with self.db.tx() as c:
            usdc = self._deal_usdc(c, deal) if deal else self.usdc_units(first)
        return {'line_id': line.line_id, 'title': kind.title(line) if kind else line.kind,
                'detail': kind.detail(line) if kind else '', 'status': self._local_status(rec, s),
                'budget_share_paise': line.budget_share_paise, 'seller': self._seller(s), 'quote_paise': first,
                'agreed_paise': int(deal['amount']) if deal and deal['state'] in LIVE_DEAL_STATES else None,
                'usdc_units': usdc, 'deal_id': deal['deal_id'] if deal else None,
                'thread_id': s['thread']['thread_id'] if s['thread'] else None}

    def source(self, task_id: str, line_id: str) -> dict:
        task = self.load(task_id)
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
        self.market.mock_quotes(rfq['rfq_id'])  # buys each quote (x402 when a quote_fetcher is configured)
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
               'agent_id': identity.get('erc8004_agent_id'), 'status': 'verified' if verified else 'rejected',
               'mode': identity.get('mode'), 'hashscan_url': identity.get('hashscan_url'),
               'reasons': list(identity.get('reasons') or reasons)}, self.clock())

    def _open_if_due(self, rfq):
        if rfq and rfq['status'] == 'SEALED' and self.clock() >= _dt(rfq['deadline']):
            self.market.unseal(rfq['rfq_id'])

    # ----- negotiation --------------------------------------------------------------------------
    def _local(self, task_id: str, line_id: str):
        task = self.load(task_id)
        line = task.line(line_id)
        if line.source_tier != 'p2p':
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
        kind = LOCAL_KINDS.get(line.kind)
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
        fees = [p['usdc_units'] for p in s['quote_fees'] if isinstance(p.get('usdc_units'), int)]
        with self.db.tx() as c:
            usdc = self._deal_usdc(c, deal) if deal else self.usdc_units(first)
        open_thread = thread is not None and deal is None and thread['status'] in ('NEGOTIATING', 'EXHAUSTED')
        return {'task_id': task_id, 'line_id': line_id, 'title': kind.title(line) if kind else line.kind,
                'detail': kind.detail(line) if kind else '', 'status': status,
                'sellers': self._sellers_checked(line, s), 'quote_fee_usdc_units': sum(fees) if fees else None,
                'first_quote_paise': first, 'agreed_paise': agreed,
                'saved_paise': first - agreed if first is not None and agreed is not None else None,
                'usdc_units': usdc, 'offers': offers, 'messages': messages,
                'can_negotiate': open_thread and thread['status'] == 'NEGOTIATING' and thread['turns'] < 6,
                'can_accept': open_thread, 'deal_id': deal['deal_id'] if deal else None}

    def _sellers_checked(self, line, s) -> list[dict]:
        kind = LOCAL_KINDS.get(line.kind)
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
                reason = 'Not a registered agent' if any('not registered' in r for r in i.get('reasons', [])) else \
                    (i.get('reasons') or ['Identity check failed'])[0]
            elif i['listing_id'] in refused:
                status, reason = 'rejected', (refused[i['listing_id']] or ['Quote refused'])[0]
            else:
                status = 'chosen' if i['listing_id'] == chosen else 'considered'
                reason = None if status == 'chosen' or i['listing_id'] in quoted else 'No eligible quote'
            agent = i.get('agent_id')
            checks = ([f'Verified agent #{agent} on Hedera' + (' (recorded)' if i.get('mode') == 'recorded' else '')]
                      + (kind.checks(line) if kind else [])) if verified else []
            out.append({'name': name, 'agent_id': str(agent) if verified and agent is not None else None,
                        'status': status, 'reason': reason, 'checks': checks, 'verified': verified,
                        'registration_url': i.get('hashscan_url')})
        return sorted(out, key=lambda x: ('chosen', 'considered', 'rejected').index(x['status']))

    def negotiate(self, task_id: str, line_id: str) -> dict:
        _, _, rec, s = self._local(task_id, line_id)
        if s['deal'] is not None or s['thread'] is None:
            raise TaskError('invalid_state', 'There is no open negotiation for this line')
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
        self.market.confirm(self._deal_for(task_id, line_id)['deal_id'])
        return self.view(task_id)

    def dispute(self, task_id: str, line_id: str) -> dict:
        self.market.dispute(self._deal_for(task_id, line_id)['deal_id'])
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

    def fill(self, task_id: str, provider: str = 'zepto') -> dict:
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
        access = self.zepto(task)
        cart = self._run(access.cart.update(access.owner, [dict(product_variant_id=product_variant_id,
                                                                store_product_id=store_product_id,
                                                                quantity=quantity)]))
        self._record_cart(task, access, cart)
        return self.view(task_id)

    def _record_cart(self, task: Task, access: ZeptoAccess, cart: dict):
        """Keep the last known cart beside the last fill (lines unchanged) so views can fall back to it."""
        filled = task.latest(FILLED_KIND) or {'provider': 'zepto', 'lines': []}
        with self.db.tx() as c:
            event(c, task.plan.party_id, FILLED_KIND,
                  {**filled, 'store_label': access.store_label, 'items': cart['items'],
                   'subtotal_paise': cart['subtotal_paise'], 'cart_hash': cart_hash(cart)}, self.clock())

    def skip(self, task_id: str, line_id: str, phrase: str) -> dict:
        task = self.load(task_id)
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
                          'detail': summary.get('detail', ''), 'total_paise': comp['total_paise'],
                          'usdc_units': self.usdc_units(comp['total_paise']) if comp['scope'] == CAKE_SCOPE else None})
        return {'request_id': req['request_id'], 'status': status, 'mode': req['mode'],
                'payment_mode': req['payment_mode'], 'components': comps, 'total_paise': req['total_paise'],
                'budget_remaining_after_paise': task.plan.budget_paise - req['total_paise'],
                'expires_at': req['expires_at'], 'escalated': bool(req.get('escalated')),
                'escalation_reason': link.get('escalation_reason')}

    # ----- view ---------------------------------------------------------------------------------
    def view(self, task_id: str, live: bool = True) -> dict:
        task = self.load(task_id)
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
        return {k: view[k] for k in ('task_id', 'buyer_id', 'title', 'request_text', 'created_at', 'stage', 'budget',
                                     'settings', 'groups', 'approval', 'receipts', 'next_actions')}

    # ----- timeline -----------------------------------------------------------------------------
    def _aggregates(self, c, task: Task) -> list[str]:
        ids = [task.plan.party_id]
        for rec in task.sourced().values():
            ids += [rec['need_id'], rec['rfq_id']]
            ids += [t['thread_id'] for t in c.all('SELECT thread_id FROM threads WHERE rfq_id=?', (rec['rfq_id'],))]
            ids += [d['deal_id'] for d in c.all('SELECT deal_id FROM deals WHERE need_id=?', (rec['need_id'],))]
        for link in task.all(APPROVAL_KIND):
            ids.append(link['request_id'])
        ids += [r['aggregate_id'] for r in c.all("SELECT aggregate_id FROM events WHERE kind='approval.granted' "
                                                 "AND payload->>'party_id'=?", (task.plan.party_id,))]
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
        hcs = delivery_status(self.db, [r['event_id'] for r in rows])
        ctx = {'plan': task.plan, 'deals': deals, 'listings': listings}
        events = []
        for r in rows:
            mapped = _describe(r, ctx)
            if mapped is None:
                continue
            title, detail, tone, category, links = mapped
            sent = (hcs.get(r['event_id']) or {}).get('delivery')
            if sent and sent.get('consensus_timestamp'):
                links = [{'label': 'HCS', 'url': f"{HASHSCAN}/transaction/{sent['consensus_timestamp']}"}] + links
            events.append({'event_id': r['event_id'], 'at': r['created_at'], 'kind': r['kind'], 'title': title,
                           'detail': detail, 'tone': tone, 'category': category, 'links': links})
        money = {'in_escrow_paise': 0, 'paid_out_paise': 0, 'refunded_paise': 0, 'quote_fees_usdc_units': 0,
                 'line_id': None}
        done: dict[str, set] = {}
        for r in rows:
            if r['kind'].startswith('settlement.'):
                done.setdefault(r['aggregate_id'], set()).add(r['kind'])
            elif r['kind'] == 'quote.paid' and isinstance(r['payload'].get('usdc_units'), int):
                money['quote_fees_usdc_units'] += r['payload']['usdc_units']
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
        return {'task_id': task_id, 'events': events, 'money': money, 'topic': _topic()}


# ----- pure helpers ------------------------------------------------------------------------------
_KIND_ORDER = {'plan.created': 0, 'party.private': 1, 'need.created': 2, 'identity.verified': 3,
               'identity.rejected': 3, 'rfq.sealed': 4, 'seller.quote_rejected': 5, 'quote.paid': 5,
               'rfq.unsealed': 6, 'policy.probe': 7, 'negotiation.turn': 8, 'deal.agreed': 9,
               'approval.requested': 10, 'task.approval_requested': 11, 'approval.granted': 12,
               'approval.approved': 13, 'approval.rejected': 13, 'approval.expired': 14, 'approval.consumed': 15,
               'policy.cap_refused': 16, 'settlement.hold': 16, 'zepto.receipt': 17, 'deal.confirmed': 18, 'settlement.release': 19,
               'deal.disputed': 18, 'dispute.resolved': 19, 'settlement.refund': 20, 'offer.refused': 9,
               'deal.refused': 16, PARTIAL_KIND: 17, 'reputation.feedback': 20}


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


def _topic() -> Optional[dict]:
    try:
        from marketplace.onchain.hcs import load_topic
        topic = load_topic()
    except Exception:
        return None
    return {'id': topic, 'url': f'{HASHSCAN}/topic/{topic}'}


def _tx_links(payload: dict) -> list[dict]:
    links = [{'label': 'HashScan', 'url': tx['hashscan']} for tx in payload.get('txs') or []
             if isinstance(tx, dict) and isinstance(tx.get('hashscan'), str)]
    if not links and isinstance(payload.get('hashscan'), str):
        links.append({'label': 'HashScan', 'url': payload['hashscan']})
    return links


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
        links = [{'label': 'Registration', 'url': p['hashscan_url']}] if p.get('hashscan_url') else []
        if kind == 'identity.verified':
            return f'{who} verified', f"ERC-8004 agent #{p.get('agent_id')} ({p.get('mode')})", 'ok', 'check', links
        reason = 'Not registered as an agent' if any('not registered' in x for x in p.get('reasons', [])) \
            else (p.get('reasons') or ['Identity check failed'])[0]
        return f'{who} rejected', reason, 'refused', 'check', links
    if kind == 'need.created':
        return 'Looking for local sellers', str(p.get('category', '')), 'ok', 'step', []
    if kind == 'rfq.sealed':
        return f"Asked {p.get('sellers')} seller(s) for sealed quotes", 'Quotes stay sealed until the deadline', \
            'pending', 'step', []
    if kind == 'seller.quote_rejected':
        return f"{name(p.get('listing_id'))} could not quote", (p.get('reasons') or [''])[0], 'refused', 'check', []
    if kind == 'quote.paid':
        units = p.get('usdc_units')
        fee = f'paid {units / 1e6:.4f} USDC' if isinstance(units, int) else 'paid'
        return f"Quote bought from {name(p.get('listing_id'))}", f'x402 · {fee}', 'ok', 'money', _tx_links(p)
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
        tried, cap = p.get('attempted_usdc_units'), p.get('max_usdc_units')
        detail = (f'{tried / 1e6:.4f} USDC tried against {cap / 1e6:.4f} USDC approved · '
                  if isinstance(tried, int) and isinstance(cap, int) else '')
        return 'Over-cap charge refused on chain', detail + 'the escrow contract reverted it (ExceedsMaxAmount); ' \
            'nothing moved', 'refused', 'check', _tx_links(p)
    if kind == 'reputation.feedback':
        tx = p.get('tx') if isinstance(p.get('tx'), dict) else {}
        links = [{'label': 'HashScan', 'url': tx['hashscan']}] if isinstance(tx.get('hashscan'), str) else []
        return f"Seller rated {p.get('score')}/100", 'ERC-8004 reputation feedback after delivery', 'ok', 'check', links
    if kind == 'settlement.hold':
        units = p.get('usdc_units')
        detail = (f'{units / 1e6:.4f} USDC · ' if isinstance(units, int) else '') + 'waiting for delivery'
        return f'{amount} held in escrow', detail + (' · test ledger' if p.get('test_mode') else ''), 'held', \
            'money', _tx_links(p)
    if kind == 'settlement.release':
        return f'{amount} paid to the seller', 'Escrow released', 'ok', 'money', _tx_links(p)
    if kind == 'settlement.refund':
        return f'{amount} refunded', 'Escrow returned to you', 'ok', 'money', _tx_links(p)
    if kind == 'deal.confirmed':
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
    return None  # private, internal or bookkeeping events (party.private, policy.probe, grants, hcs.*)
