"""Autopilot: one task, end to end, with no clicks.

The buyer's agent sources every local line, negotiates agent-to-agent with the sellers' agents until a deal, a
walk-away or the round limit, fills the store carts, then asks for approval. In ``trusted_within_limits`` mode an
approval under the buyer's limits is issued by policy and Scout pays at once; otherwise the run stops at one approval
card and :meth:`Autopilot.after_approval` finishes it. Real-money tasks (``payment_mode == 'real'``) always wait for a
human. Every step goes through ``TaskService``, so credits, guardrails and the approval gate apply unchanged.

Progress is recorded as ``autopilot.*`` events on the task (fixed payloads, never exception or counterparty text).
"""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from marketplace.agents.negotiators import WALK_AWAY
from marketplace.db import event, loads

log = logging.getLogger(__name__)

STARTED, STEP, AWAITING, DONE, STOPPED = ('autopilot.started', 'autopilot.step', 'autopilot.awaiting_approval',
                                          'autopilot.done', 'autopilot.stopped')
ENDS = (AWAITING, DONE, STOPPED)
STOP_REASONS = {'out_of_credits': 'out_of_credits', 'over_limits': 'over_limits', 'payment_refused': 'payment_failed',
                'payment_failed': 'payment_failed', 'insufficient_wallet_balance': 'insufficient_wallet_balance'}
MAX_TURNS = 6  # the marketplace closes a thread after six turns


class Autopilot:
    def __init__(self, tasks, db, clock=None):
        self.tasks, self.db = tasks, db
        self.clock = clock or tasks.clock
        self._pool: Optional[ThreadPoolExecutor] = None

    # ----- events ---------------------------------------------------------------------------------
    def _event(self, task_id: str, kind: str, payload: Optional[dict] = None) -> None:
        with self.db.tx() as c:
            event(c, task_id, kind, payload or {}, self.clock())

    def _step(self, task_id: str, step: str, line_id: Optional[str] = None) -> None:
        self._event(task_id, STEP, {'step': step, **({'line_id': line_id} if line_id else {})})

    # ----- run ------------------------------------------------------------------------------------
    def start(self, task_id: str) -> None:
        """Run in the background (one worker per server: the database pool is small)."""
        if self._pool is None:
            self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='autopilot')
        self._pool.submit(self._safe_run, task_id)

    def _safe_run(self, task_id: str) -> None:
        try:
            self.run(task_id)
        except Exception:  # run() already records a stop; never let the worker die silently
            log.exception('autopilot run failed for %s', task_id)

    def run(self, task_id: str) -> dict:
        from marketplace.tasks import TaskError
        self._event(task_id, STARTED)
        try:
            skipped = self._negotiate_all(task_id)
            self._fill(task_id)
            return self._approve_and_pay(task_id, skipped)
        except TaskError as exc:
            return self._stop(task_id, STOP_REASONS.get(exc.code, 'error'))
        except Exception:
            log.exception('autopilot step failed for %s', task_id)
            return self._stop(task_id, 'error')

    def after_approval(self, task_id: str) -> dict:
        """The human approved: pay now and finish. An expired approval is requested again (one new card)."""
        from marketplace.tasks import TaskError
        view = self.tasks.view(task_id)
        approval = view.get('approval') or {}
        try:
            if approval.get('status') == 'expired':
                self.tasks.request_approval(task_id)
                self._event(task_id, AWAITING)
                return self._with_summary(task_id)
            self._step(task_id, 'pay')
            self.tasks.execute(task_id)
        except TaskError as exc:
            if exc.code in ('approval_expired', 'approval_required', 'approval_mismatch'):
                self.tasks.request_approval(task_id)
                self._event(task_id, AWAITING)
                return self._with_summary(task_id)
            return self._stop(task_id, STOP_REASONS.get(exc.code, 'error'))
        return self._done(task_id, self._skipped(task_id))

    def resume_stuck(self) -> int:
        """On server start: a run that started and never ended was cut off by a restart; mark it stopped."""
        with self.db.tx() as c:
            rows = c.all("SELECT DISTINCT aggregate_id FROM events s WHERE kind=? AND NOT EXISTS ("
                         "SELECT 1 FROM events e WHERE e.aggregate_id=s.aggregate_id AND e.kind IN (?,?,?) "
                         "AND e.created_at>=s.created_at)", (STARTED, *ENDS))
        for r in rows:
            self._event(r['aggregate_id'], STOPPED, {'reason': 'restart'})
        return len(rows)

    # ----- steps ----------------------------------------------------------------------------------
    def _state(self, task_id: str, line_id: str) -> tuple[object, Optional[dict], dict]:
        task = self.tasks.load(task_id)
        return next((l, r, s) for l, r, s in self.tasks._local_lines(task) if l.line_id == line_id)

    @staticmethod
    def _walked(s: dict) -> bool:
        buyer = [m for m in s.get('messages') or [] if m.get('role') == 'buyer']
        return bool(buyer) and buyer[-1].get('text') == WALK_AWAY

    def _negotiate_all(self, task_id: str) -> list[dict]:
        task = self.tasks.load(task_id)
        skipped = []
        for line, rec, s in self.tasks._local_lines(task):
            title = getattr(line, 'phrase', None) or line.line_id
            if s['deal'] is not None:
                continue
            if rec is None:
                self._step(task_id, 'source', line.line_id)
                self.tasks.source(task_id, line.line_id)
            self._step(task_id, 'negotiate', line.line_id)
            for _ in range(MAX_TURNS):
                _, _, s = self._state(task_id, line.line_id)
                t = s['thread']
                if s['deal'] is not None or t is None or t['status'] != 'NEGOTIATING' or self._walked(s):
                    break
                try:
                    self.tasks.negotiate(task_id, line.line_id)
                except ValueError:  # the thread closed or changed under us: settle with what exists
                    break
            _, _, s = self._state(task_id, line.line_id)
            if s['deal'] is None and s['thread'] is not None and not self._walked(s):
                try:
                    self.tasks.accept(task_id, line.line_id)
                except ValueError:
                    pass
                _, _, s = self._state(task_id, line.line_id)
            if s['deal'] is None:
                reason = 'no_seller_within_limits' if s['thread'] is not None else 'no_quotes'
                skipped.append({'title': title, 'reason': reason})
        if skipped:
            self._event(task_id, 'autopilot.skipped', {'lines': skipped})
        return skipped

    def _fill(self, task_id: str) -> None:
        from marketplace.tasks import TaskError
        task = self.tasks.load(task_id)
        if not any(getattr(l, 'tier', None) in ('quick', 'ecommerce') for l in task.plan.lines):
            return
        self._step(task_id, 'fill')
        try:
            self.tasks.fill(task_id, None)
        except TaskError as exc:
            if exc.code != 'invalid_state':  # "no store lines to fill" is not a stop
                raise

    def _approve_and_pay(self, task_id: str, skipped: list[dict]) -> dict:
        from marketplace.tasks import TaskError
        self._step(task_id, 'approve')
        try:
            view = self.tasks.request_approval(task_id)
        except TaskError as exc:
            if exc.code == 'invalid_state':  # nothing could be bought
                return self._done(task_id, skipped)
            raise
        approval = view.get('approval') or {}
        if approval.get('status') == 'approved' and approval.get('payment_mode', 'test') == 'test':
            self._step(task_id, 'pay')
            self.tasks.execute(task_id)
            return self._done(task_id, skipped)
        self._event(task_id, AWAITING)
        return self._with_summary(task_id)

    def _stop(self, task_id: str, reason: str) -> dict:
        self._event(task_id, STOPPED, {'reason': reason})
        return self._with_summary(task_id)

    def _done(self, task_id: str, skipped: list[dict]) -> dict:
        view = self._with_summary(task_id, skipped)
        self._event(task_id, DONE, {'summary': view['summary']})
        return view

    # ----- summary --------------------------------------------------------------------------------
    def _skipped(self, task_id: str) -> list[dict]:
        with self.db.tx() as c:
            row = c.one("SELECT payload FROM events WHERE aggregate_id=? AND kind='autopilot.skipped' "
                        "ORDER BY created_at DESC LIMIT 1", (task_id,))
        return (loads(row['payload']) or {}).get('lines', []) if row else []

    def _with_summary(self, task_id: str, skipped: Optional[list[dict]] = None) -> dict:
        view = self.tasks.view(task_id)
        view['summary'] = summarize(self.tasks, task_id, self._skipped(task_id) if skipped is None else skipped)
        return view


def summarize(tasks, task_id: str, skipped: list[dict]) -> dict:
    """What was bought (succeeded payments only), what was skipped and why, and the total charged."""
    from marketplace.party_checkout import CAKE_SCOPE, STORE_SCOPE
    from marketplace.tasks import PAID_KIND, STORE_LABELS
    task = tasks.load(task_id)
    local_titles = [getattr(l, 'phrase', '') for l in task.plan.lines if getattr(l, 'tier', None) == 'local']
    bought = []
    for p in task.all(PAID_KIND):
        if p.get('status') != 'succeeded':
            continue
        scope = p.get('scope', '')
        if scope == CAKE_SCOPE:
            bought.append({'title': (local_titles[0] if local_titles else 'Local order').capitalize(),
                           'merchant': p.get('payee'), 'amount_paise': p.get('amount_paise'), 'kind': 'deal'})
        else:
            store = scope[len(STORE_SCOPE):] if scope.startswith(STORE_SCOPE) else scope
            bought.append({'title': f"{STORE_LABELS.get(store, store)} cart", 'merchant': STORE_LABELS.get(store, store),
                           'amount_paise': p.get('amount_paise'), 'kind': 'store'})
    return {'bought': bought, 'skipped': list(skipped), 'total_paise': sum(b['amount_paise'] or 0 for b in bought),
            'charged_by': 'stripe_sandbox'}


def state(db, task_id: str) -> Optional[dict]:
    """The run's state for the view: None when the task never ran on autopilot."""
    with db.tx() as c:
        rows = c.all("SELECT kind, payload FROM events WHERE aggregate_id=? AND kind IN (?,?,?,?,?) "
                     "ORDER BY created_at, event_id", (task_id, STARTED, STEP, AWAITING, DONE, STOPPED))
    if not rows:
        return None
    last_end = max((i for i, r in enumerate(rows) if r['kind'] in ENDS), default=-1)
    last_start = max((i for i, r in enumerate(rows) if r['kind'] == STARTED), default=-1)
    steps = [loads(r['payload']) for r in rows[max(last_start, 0):] if r['kind'] == STEP]
    if last_end < 0 or last_start > last_end or (last_end >= 0 and any(
            r['kind'] == STEP for r in rows[last_end + 1:])):
        status = 'running'
        reason = None
    else:
        end = rows[last_end]
        status = {AWAITING: 'awaiting_approval', DONE: 'done', STOPPED: 'stopped'}[end['kind']]
        reason = (loads(end['payload']) or {}).get('reason')
    return {'status': status, 'step': steps[-1] if steps else None, 'reason': reason}


def attach(tasks, view: dict) -> dict:
    """Add ``autopilot`` (run state) and, once something was bought or the run ended, ``summary`` to a task view."""
    run = state(tasks.db, view['task_id'])
    view['autopilot'] = run
    if run is not None and run['status'] != 'running':
        with tasks.db.tx() as c:
            row = c.one("SELECT payload FROM events WHERE aggregate_id=? AND kind='autopilot.skipped' "
                        "ORDER BY created_at DESC LIMIT 1", (view['task_id'],))
        view['summary'] = summarize(tasks, view['task_id'], (loads(row['payload']) or {}).get('lines', []) if row else [])
    return view
