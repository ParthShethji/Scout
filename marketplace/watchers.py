"""Watchers (I2): price-drop and restock alerts that become tasks needing the user's approval.

A watch is the user's own standing instruction ("tell me when ghee is at or below ₹600 on Instamart"). Scout checks
it on a schedule; each check costs one ``consumer_alert`` credit. When it hits, the watch creates an ordinary task
(through ``TaskService.create``) and stops. The task then waits for the user's approval like any other: a watcher
never pays.

State is append-only in ``events`` (aggregate = the watch id), so no schema change is needed:

  watch.created       buyer_id, phrase, provider, target_price_paise (the user's own number, owner-only), restock
  watch.claimed       n, at: a check was claimed for this tick; written under the db advisory lock
  watch.checked       n, in_stock, price_paise, pin: what the check saw
  watch.check_failed  n, code: the provider failed; nothing is charged and the watch keeps watching
  watch.state         seq, status (watching | paused_no_credits | hit | stopped) and, on a hit, task_id/reason

The meter key is deterministic from the action: ``watch:{watch_id}:check:{n}``. Credits are checked BEFORE the
provider call; with none, the watch pauses (``paused_no_credits``) and resumes when credits return. The target
price lives only here: the task text handed to the planner model is the phrase and the store, never the target.
The same watch is never checked twice by overlapping ticks: the claim is written under ``db.tx()``'s advisory
lock, after re-reading the watch.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional
from uuid import uuid4

from marketplace.core.contracts import ProviderError
from marketplace.db import event, loads
from marketplace.payments.billing import EVENT_CREDITS, has_credits

log = logging.getLogger(__name__)

CREATED, CLAIMED, CHECKED, FAILED, STATE = ('watch.created', 'watch.claimed', 'watch.checked',
                                            'watch.check_failed', 'watch.state')
WATCHING, PAUSED, HIT, STOPPED = 'watching', 'paused_no_credits', 'hit', 'stopped'
TERMINAL = (HIT, STOPPED)
STORE_LABELS = {'zepto': 'Zepto', 'instamart': 'Instamart', 'shopify': 'Shopify stores'}
DEFAULT_INTERVAL = 600
MAX_PHRASE = 120
SEARCH_LIMIT = 10


class WatchError(Exception):
    """A refusal with fixed text; request content is never echoed."""

    def __init__(self, code: str, message: str, status: int = 422):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def _run(coro):
    """Run a provider coroutine from sync code (the scheduler thread or a threadpool route)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    box: dict = {}

    def target():
        try:
            box['value'] = asyncio.run(coro)
        except BaseException as exc:  # re-raised in the caller
            box['error'] = exc
    thread = threading.Thread(target=target)
    thread.start()
    thread.join()
    if 'error' in box:
        raise box['error']
    return box['value']


def _fold(rows: list[dict]) -> dict[str, dict]:
    """watch_id -> current state, from that watch's events."""
    by: dict[str, list[dict]] = {}
    for r in rows:
        by.setdefault(r['aggregate_id'], []).append({**r, 'payload': loads(r['payload'])})
    out = {}
    for wid, evs in by.items():
        created = next((e for e in evs if e['kind'] == CREATED), None)
        if created is None:
            continue
        p = created['payload']
        claims = sorted((e for e in evs if e['kind'] == CLAIMED), key=lambda e: e['payload']['n'])
        checks = sorted((e for e in evs if e['kind'] == CHECKED), key=lambda e: e['payload']['n'])
        states = sorted((e for e in evs if e['kind'] == STATE), key=lambda e: e['payload']['seq'])
        last_state = states[-1]['payload'] if states else {'seq': 0, 'status': WATCHING}
        pin = next((c['payload']['pin'] for c in reversed(checks) if c['payload'].get('pin')), None)
        last = checks[-1] if checks else None
        hit = next((s['payload'] for s in states if s['payload']['status'] == HIT), None)
        out[wid] = {
            'watch_id': wid, 'buyer_id': p['buyer_id'], 'phrase': p['phrase'], 'provider': p['provider'],
            'target_price_paise': p.get('target_price_paise'), 'restock': bool(p['restock']),
            'status': last_state['status'], 'seq': last_state['seq'], 'created_at': created['created_at'],
            'n': claims[-1]['payload']['n'] if claims else 0,
            'last_claim_at': _dt(claims[-1]['payload']['at']) if claims else None,
            'last_checked_at': (last['created_at'] if last else created['created_at']),
            'prev_in_stock': last['payload']['in_stock'] if last else None, 'pin': pin,
            'task_id': (hit or {}).get('task_id'), 'reason': (hit or {}).get('reason')}
    return out


def _public(state: dict) -> dict:
    keys = ('watch_id', 'phrase', 'provider', 'restock', 'status', 'last_checked_at')
    out = {k: state[k] for k in keys}
    if state['target_price_paise'] is not None:
        out['target_price_paise'] = state['target_price_paise']
    if state['task_id']:
        out['task_id'] = state['task_id']
    return out


class WatchService:
    """``WatchService(db, providers, meter, clock)``; ``tasks`` is the TaskService hits create tasks through
    (anything with ``create(buyer_id, text) -> dict`` carrying ``task_id``). ``min_gap_seconds`` is the least time
    between two checks of one watch: it is what makes an overlapping scheduler tick a no-op."""

    def __init__(self, db, providers: dict, meter, clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 *, tasks=None, min_gap_seconds: float = DEFAULT_INTERVAL / 2):
        self.db, self.providers, self.meter, self.clock = db, providers, meter, clock
        self.tasks, self.min_gap = tasks, timedelta(seconds=min_gap_seconds)

    # ----- reads ----------------------------------------------------------------------------------
    def _states(self, c, watch_id: Optional[str] = None, buyer_id: Optional[str] = None) -> dict[str, dict]:
        if watch_id:
            rows = c.all("SELECT aggregate_id,kind,payload,created_at FROM events WHERE aggregate_id=? AND kind LIKE ?",
                         (watch_id, 'watch.%'))
        elif buyer_id:
            rows = c.all("SELECT aggregate_id,kind,payload,created_at FROM events WHERE aggregate_id IN "
                         "(SELECT aggregate_id FROM events WHERE kind=? AND payload->>'buyer_id'=?) AND kind LIKE ?",
                         (CREATED, buyer_id, 'watch.%'))
        else:
            rows = c.all("SELECT aggregate_id,kind,payload,created_at FROM events WHERE kind LIKE ?", ('watch.%',))
        return _fold(rows)

    def get(self, watch_id: str) -> Optional[dict]:
        with self.db.tx() as c:
            state = self._states(c, watch_id).get(watch_id)
        return _public(state) if state else None

    def owner_of(self, watch_id: str) -> Optional[str]:
        with self.db.tx() as c:
            state = self._states(c, watch_id).get(watch_id)
        return state['buyer_id'] if state else None

    def list(self, buyer_id: str) -> list[dict]:
        with self.db.tx() as c:
            states = self._states(c, buyer_id=buyer_id)
        return [_public(s) for s in sorted(states.values(), key=lambda s: _dt(s['created_at']), reverse=True)]

    # ----- writes ---------------------------------------------------------------------------------
    def create(self, buyer_id: str, phrase: str, provider: str, target_price_paise: Optional[int], restock: bool) -> dict:
        phrase = (phrase or '').strip()
        if not phrase or len(phrase) > MAX_PHRASE:
            raise WatchError('invalid_request', 'Say what to watch (up to 120 characters)')
        if provider not in self.providers:
            raise WatchError('invalid_request', 'That store is not available for watchers')
        if target_price_paise is not None and (isinstance(target_price_paise, bool) or not isinstance(target_price_paise, int)
                                               or target_price_paise <= 0):
            raise WatchError('invalid_request', 'The target price must be a positive amount')
        if target_price_paise is None and not restock:
            raise WatchError('invalid_request', 'Set a target price, restock, or both')
        watch_id = 'watch-' + uuid4().hex[:16]
        with self.db.tx() as c:
            event(c, watch_id, CREATED, {'buyer_id': buyer_id, 'phrase': phrase, 'provider': provider,
                                         'target_price_paise': target_price_paise, 'restock': bool(restock)}, self.clock())
        return self.get(watch_id)

    def _set_status(self, c, state: dict, status: str, **extra) -> None:
        event(c, state['watch_id'], STATE, {'seq': state['seq'] + 1, 'status': status, **extra}, self.clock())

    def stop(self, watch_id: str, owner: Optional[str] = None) -> dict:
        with self.db.tx() as c:
            state = self._states(c, watch_id).get(watch_id)
            if state is None or (owner is not None and state['buyer_id'] != owner):
                raise WatchError('not_found', 'Watcher not found', 404)
            if state['status'] != STOPPED:
                self._set_status(c, state, STOPPED)
        return self.get(watch_id)

    # ----- the scheduler's entry point --------------------------------------------------------------
    def _due(self, state: dict, now: datetime) -> bool:
        return state['last_claim_at'] is None or now - state['last_claim_at'] >= self.min_gap

    def _credit_pass(self, now: datetime) -> None:
        """Pause or resume watches by credits. Runs outside any transaction (has_credits opens its own)."""
        with self.db.tx() as c:
            states = [s for s in self._states(c).values() if s['status'] in (WATCHING, PAUSED)]
        cost = EVENT_CREDITS['consumer_alert']
        for s in states:
            if s['status'] == WATCHING and not self._due(s, now):
                continue
            funded = has_credits(s['buyer_id'], cost, db=self.db)
            want = WATCHING if funded else PAUSED
            if want == s['status']:
                continue
            with self.db.tx() as c:  # re-read: a stop may have landed meanwhile
                fresh = self._states(c, s['watch_id']).get(s['watch_id'])
                if fresh and fresh['status'] == s['status']:
                    self._set_status(c, fresh, want)

    def _claim(self, now: datetime) -> list[dict]:
        """Claim every due watch under the db lock: the loser of an overlapping tick finds the claim and skips."""
        claimed = []
        with self.db.tx() as c:
            for s in self._states(c).values():
                if s['status'] == WATCHING and self._due(s, now):
                    s['n'] += 1
                    event(c, s['watch_id'], CLAIMED, {'n': s['n'], 'at': now.isoformat()}, self.clock())
                    claimed.append(s)
        return claimed

    def check_due(self, now: Optional[datetime] = None) -> list[dict]:
        """Check every due watch once; returns the hits (each already turned into a task)."""
        now = now or self.clock()
        self._credit_pass(now)
        hits = []
        for state in self._claim(now):
            try:
                hit = self._check(state)
            except Exception:
                log.exception('watch check failed for %s', state['watch_id'])
                continue
            if hit:
                hits.append(hit)
        return hits

    def _search(self, state: dict) -> list[CartItemLike]:
        provider = self.providers[state['provider']]
        return _run(provider.search(state['buyer_id'], state['phrase'], SEARCH_LIMIT))

    def _check(self, state: dict) -> Optional[dict]:
        wid, n = state['watch_id'], state['n']
        try:
            items = self._search(state)
        except ProviderError as exc:
            self._append(wid, FAILED, {'n': n, 'code': exc.code})
            return None
        except Exception:
            log.exception('watch provider call failed for %s', wid)
            self._append(wid, FAILED, {'n': n, 'code': 'unavailable'})
            return None
        self._meter(state)
        pin, match = state['pin'], None
        if pin:
            match = next((i for i in items if (i.product_id, i.variant_id) == (pin['product_id'], pin['variant_id'])), None)
        elif items:
            match = items[0]  # the best match for the phrase becomes the watched product
            pin = {'product_id': match.product_id, 'variant_id': match.variant_id}
        price = match.unit_price_paise if match else None
        self._append(wid, CHECKED, {'n': n, 'in_stock': match is not None, 'price_paise': price,
                                    'pin': pin if match else None})
        reason = None
        if match is not None:
            target = state['target_price_paise']
            if target is not None and price <= target:
                reason = 'price_drop'
            elif state['restock'] and state['prev_in_stock'] is False:
                reason = 'restock'
        if reason is None:
            return None
        return self._hit(state, reason, price)

    def _meter(self, state: dict) -> None:
        key = f"watch:{state['watch_id']}:check:{state['n']}"
        with self.db.tx() as c:
            row = c.one('SELECT stripe_customer_id FROM buyer_agents WHERE buyer_id=?', (state['buyer_id'],))
        customer = (row or {}).get('stripe_customer_id')
        if customer:
            self.meter.record(stripe_customer_id=customer, event='consumer_alert', idempotency_key=key)

    def _hit(self, state: dict, reason: str, price: Optional[int]) -> Optional[dict]:
        label = STORE_LABELS.get(state['provider'], state['provider'])
        text = f"Buy {state['phrase']} from {label}"  # never the target price: this text reaches the planner model
        try:
            task = self.tasks.create(state['buyer_id'], text)
        except Exception:
            log.exception('watch %s hit but its task could not be created; will retry', state['watch_id'])
            return None
        task_id = task['task_id']
        with self.db.tx() as c:
            fresh = self._states(c, state['watch_id']).get(state['watch_id'])
            if fresh and fresh['status'] == WATCHING:
                self._set_status(c, fresh, HIT, task_id=task_id, reason=reason, price_paise=price)
        return {'watch_id': state['watch_id'], 'buyer_id': state['buyer_id'], 'task_id': task_id, 'reason': reason,
                'price_paise': price}

    def _append(self, watch_id: str, kind: str, payload: dict) -> None:
        with self.db.tx() as c:
            event(c, watch_id, kind, payload, self.clock())


CartItemLike = object


# ----- background scheduler ---------------------------------------------------------------------------
def watch_interval(env=None) -> float:
    env = os.environ if env is None else env
    try:
        value = float(env.get('SCOUT_WATCH_INTERVAL_SECONDS') or DEFAULT_INTERVAL)
    except ValueError:
        return DEFAULT_INTERVAL
    return value if value > 0 else DEFAULT_INTERVAL


def start_scheduler(service, env=None) -> Optional[threading.Thread]:
    """Daemon thread calling ``service.check_due`` every SCOUT_WATCH_INTERVAL_SECONDS (default 600). Never starts
    under pytest, and never without a service."""
    if service is None or 'pytest' in sys.modules or os.environ.get('PYTEST_CURRENT_TEST'):
        return None
    interval, stop = watch_interval(env), threading.Event()

    def loop():
        while not stop.is_set():
            try:
                service.check_due(datetime.now(timezone.utc))
            except Exception:
                log.exception('watch scheduler tick failed; retrying next interval')
            stop.wait(interval)
    thread = threading.Thread(target=loop, name='scout-watchers', daemon=True)
    thread.stop_event = stop
    thread.start()
    return thread
