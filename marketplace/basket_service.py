from __future__ import annotations

import asyncio
import hashlib
import json
import time
from copy import deepcopy
from datetime import datetime, timedelta

from commerce.discovery.contracts import DiscoveryOffer, LineRequest, identity, now
from commerce.discovery.eligibility import evaluate
from commerce.discovery.providers import ProviderError


class Conflict(ValueError):
    pass


class StaleLine(Exception):
    """Cancellation of one line must not cancel unrelated lines in an operation."""


def emit(basket, kind, **payload):
    basket['events'].append(dict(sequence=len(basket['events']) + 1, schema_version=1,
                                kind=kind, at=now().isoformat(), **payload))


def line_at(basket, line_id):
    line = basket['lines'].get(line_id)
    if not line or line['archived']:
        raise KeyError('Line not found')
    return line


class BasketService:
    def __init__(self, repository, coordinator, *, clock=now, validation=None):
        self.repository, self.coordinator, self.clock = repository, coordinator, clock
        from commerce.discovery.validation import OptionalValidation
        self.validation = validation or OptionalValidation()

    def _command(self, owner, key, payload, expected, action):
        if not key or len(key) > 200:
            raise ValueError('An idempotency key of 1-200 characters is required')
        fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()

        def apply(basket):
            saved = basket['commands'].get(key)
            if saved:
                if saved['fingerprint'] != fingerprint:
                    raise Conflict('Idempotency key already used for another command')
                return saved['result']
            if expected != basket['revision']:
                raise Conflict('Basket revision changed; reload before editing')
            result = action(basket)
            basket['revision'] += 1
            basket['updated_at'] = self.clock().isoformat()
            result = {**result, 'revision': basket['revision']}
            basket['commands'][key] = dict(fingerprint=fingerprint, result=deepcopy(result))
            return result
        return self.repository.mutate(owner, apply)

    def add(self, owner, key, revision, requests):
        if not 1 <= len(requests) <= 50:
            raise ValueError('Add between 1 and 50 lines')
        requests = [LineRequest.model_validate(r) for r in requests]
        # Structured text still needs the financial privacy boundary.
        from commerce.discovery.interpretation import sanitize_line
        requests = [sanitize_line(r) for r in requests]

        def action(basket):
            ids = []
            for request in requests:
                line_id = identity()
                basket['lines'][line_id] = dict(line_id=line_id, revision=1, request=request.model_dump(mode='json'),
                    archived=False, discovery='not_started', selection='unselected', handoff='not_ready',
                    candidates=[], allocations=[], attempts=[], assessments=[], cursor=0, active_operation=None)
                ids.append(line_id)
            emit(basket, 'lines.added', line_ids=ids)
            return {'line_ids': ids}
        return self._command(owner, key, dict(command='add', requests=[r.model_dump(mode='json') for r in requests]), revision, action)

    def edit(self, owner, key, revision, line_id, request=None, archive=False):
        from commerce.discovery.interpretation import sanitize_line
        normalized = sanitize_line(LineRequest.model_validate(request)).model_dump(mode='json') if request else None

        def action(basket):
            line = line_at(basket, line_id)
            line.setdefault('history', []).append(dict(revision=line['revision'], request=line['request']))
            line['revision'] += 1
            if normalized:
                line['request'] = normalized
            elif not archive:
                raise ValueError('An updated request is required')
            line.update(archived=archive, discovery='not_started', selection='stale' if line['allocations'] else 'unselected',
                        handoff='not_ready', candidates=[], allocations=[], cursor=0, active_operation=None)
            emit(basket, 'line.archived' if archive else 'line.edited', line_id=line_id, line_revision=line['revision'])
            return {'line_id': line_id}
        return self._command(owner, key, dict(command='edit', line_id=line_id, request=normalized, archive=archive), revision, action)

    def set_budget(self, owner, key, revision, budget_paise):
        if budget_paise is not None and (type(budget_paise) is not int or budget_paise <= 0):
            raise ValueError('Budget must be positive integer paise')
        def action(basket):
            basket['budget_paise'] = budget_paise
            for line in basket['lines'].values():
                line['handoff'] = 'not_ready'
            emit(basket, 'budget.changed')
            return {}
        return self._command(owner, key, dict(command='budget', budget_paise=budget_paise), revision, action)

    def start(self, owner, key, revision, line_ids, mode='search'):
        if mode not in {'search', 'further', 'compare'} or not line_ids or len(set(line_ids)) != len(line_ids):
            raise ValueError('Choose distinct lines and a valid discovery mode')
        def action(basket):
            operation_id = identity()
            targets = {}
            for line_id in line_ids:
                line = line_at(basket, line_id)
                if mode == 'search' and line['discovery'] == 'matched':
                    continue
                targets[line_id] = line['revision']
                line.update(discovery='searching', active_operation=operation_id)
            if not targets:
                raise Conflict('These lines are already matched; use compare or search further')
            basket['operations'][operation_id] = dict(operation_id=operation_id, status='queued', targets=targets,
                mode=mode, lease_until=None, lease_token=None, completed=[], model_calls={}, created_at=self.clock().isoformat())
            emit(basket, 'discovery.queued', operation_id=operation_id, line_ids=list(targets))
            return {'operation_id': operation_id}
        return self._command(owner, key, dict(command='discover', lines=line_ids, mode=mode), revision, action)

    def cancel(self, owner, key, revision, operation_id):
        def action(basket):
            op = basket['operations'].get(operation_id)
            if not op:
                raise KeyError('Operation not found')
            if op['status'] in {'queued', 'running'}:
                op.update(status='cancelled', lease_until=None)
                for line_id in op['targets']:
                    line = basket['lines'][line_id]
                    if line['active_operation'] == operation_id:
                        line.update(active_operation=None, discovery='incomplete')
                emit(basket, 'discovery.cancelled', operation_id=operation_id)
            return {'operation_id': operation_id, 'status': op['status']}
        return self._command(owner, key, dict(command='cancel', operation_id=operation_id), revision, action)

    async def run_pending(self, owner):
        started = time.monotonic()
        def claim(basket):
            for op in basket['operations'].values():
                if op['status'] not in {'queued', 'running'}:
                    continue
                if op['lease_until'] and datetime.fromisoformat(op['lease_until']) > self.clock():
                    continue
                op.update(status='running', lease_token=identity(),
                          lease_until=(self.clock() + timedelta(seconds=self.coordinator.deadline + 30)).isoformat())
                return deepcopy(op)
            return None
        op = self.repository.mutate(owner, claim)
        if not op:
            return False
        token, op_id = op['lease_token'], op['operation_id']

        def valid(basket, line_id, revision):
            current = basket['operations'][op_id]
            line = basket['lines'].get(line_id)
            return (current['lease_token'] == token and current['status'] == 'running'
                    and line and not line['archived'] and line['revision'] == revision
                    and line['active_operation'] == op_id)

        async def run_line(line_id, revision):
            basket = self.repository.read(owner)
            if not valid(basket, line_id, revision) or line_id in op['completed']:
                return
            line = basket['lines'][line_id]
            request = LineRequest.model_validate(line['request'])

            async def save(result, final=False):
                def commit(basket):
                    if not valid(basket, line_id, revision):
                        raise StaleLine()
                    current = basket['lines'][line_id]
                    # Preserve earlier-tier and selected snapshots during comparison/continuation.
                    retained = current['candidates'] if op['mode'] in {'further', 'compare'} else []
                    selected = {a['snapshot_id'] for a in current['allocations']}
                    retained += [c for c in current['candidates'] if c['offer']['snapshot_id'] in selected]
                    combined = {c['offer']['snapshot_id']: c for c in retained + [c.model_dump(mode='json') for c in result.candidates]}
                    current.update(candidates=list(combined.values()), cursor=result.cursor,
                        discovery=result.status if final else 'searching', attempts=[a.model_dump() for a in result.attempts],
                        assessments=[a.model_dump() for a in result.assessments], warnings=result.warnings)
                    if final:
                        current['active_operation'] = None
                        basket['operations'][op_id]['completed'].append(line_id)
                        basket['operations'][op_id]['model_calls'][line_id] = result.model_calls
                    emit(basket, 'discovery.line_completed' if final else 'discovery.progress',
                         operation_id=op_id, line_id=line_id, status=current['discovery'])
                self.repository.mutate(owner, commit)
            try:
                result = await self.coordinator.discover(owner, request,
                    cursor=line['cursor'] if op['mode'] == 'further' else 0,
                    compare=op['mode'] == 'compare', progress=save)
                await save(result, final=True)
            except StaleLine:
                return

        try:
            await asyncio.gather(*(run_line(line_id, rev) for line_id, rev in op['targets'].items()))
        except asyncio.CancelledError:
            # Lease expires and another worker resumes durable work.
            raise
        except Exception:
            def fail(basket):
                current = basket['operations'][op_id]
                if current['lease_token'] == token:
                    current.update(status='failed', lease_until=None)
                    for line_id, rev in op['targets'].items():
                        line = basket['lines'][line_id]
                        if line['active_operation'] == op_id:
                            line.update(discovery='incomplete', active_operation=None)
                    emit(basket, 'discovery.failed', operation_id=op_id)
            self.repository.mutate(owner, fail)
            raise
        snapshot = self.repository.read(owner)
        summaries = []
        for line_id, revision in op['targets'].items():
            line = snapshot['lines'][line_id]
            if line['revision'] != revision or line['archived']:
                continue
            # Only semantic ambiguity warrants review. Unknown fees/stock/auth do not.
            if line['request']['unresolved']:
                summaries.extend(dict(request=line['request']['text'], title=c['offer']['title'],
                    attributes=c['offer']['attributes']) for c in line['candidates'][:4])
        current_op = snapshot['operations'][op_id]
        remaining = self.coordinator.deadline - (time.monotonic() - started)
        assessment = (await self.validation.assess(summaries[:4], timeout=min(10, remaining))
                      if remaining > 0 and current_op['status'] == 'running' and current_op['lease_token'] == token
                      else {'outcome': 'not_run', 'scores': None, 'calls': {}})
        def finish(basket):
            current = basket['operations'][op_id]
            if current['lease_token'] == token and current['status'] == 'running':
                current.update(status='completed', lease_until=None)
                current['optional_validation'] = assessment
                emit(basket, 'discovery.completed', operation_id=op_id)
        self.repository.mutate(owner, finish)
        return True

    @staticmethod
    def current_delivery(basket, offer):
        context = offer.get('connection_id') or ''
        if offer['provider_id'] not in {'zepto', 'instamart'} or ':' not in context:
            return True
        row = basket.get('provider_connections', {}).get(offer['provider_id']) or {}
        expected = row.get('connection_id', '') + ':' + row.get('delivery', {}).get('version', '')
        return context == expected and row.get('status') in {'reviewed', 'connected_unreviewed'}

    def select(self, owner, key, revision, line_id, allocations):
        def action(basket):
            line = line_at(basket, line_id)
            request = LineRequest.model_validate(line['request'])
            if not allocations or (len(allocations) > 1 and not request.allow_split_quantity):
                raise ValueError('Quantity splitting requires explicit permission')
            if len({a['snapshot_id'] for a in allocations}) != len(allocations):
                raise ValueError('Duplicate allocation')
            if any(type(a['quantity']) is not int or a['quantity'] <= 0 for a in allocations):
                raise ValueError('Allocation quantities must be positive integers')
            if sum(a['quantity'] for a in allocations) != request.quantity:
                raise ValueError('Allocations must cover exactly the requested quantity')
            candidates = {c['offer']['snapshot_id']: c for c in line['candidates']}
            for allocation in allocations:
                candidate = candidates.get(allocation['snapshot_id'])
                if not candidate:
                    raise ValueError('Select a saved candidate')
                if not self.current_delivery(basket, candidate['offer']):
                    raise Conflict('Delivery address changed; search again before selecting')
                offer = DiscoveryOffer.model_validate(candidate['offer'])
                check_request = request.model_copy(update={'quantity': allocation['quantity']})
                if evaluate(check_request, offer, clock=self.clock, relevance=candidate['relevance']).eligibility == 'rejected':
                    raise Conflict('Offer no longer satisfies the request')
            line.update(allocations=deepcopy(allocations), selection='selected', handoff='not_ready')
            emit(basket, 'line.selected', line_id=line_id, snapshot_ids=[a['snapshot_id'] for a in allocations])
            return {'line_id': line_id}
        return self._command(owner, key, dict(command='select', line_id=line_id, allocations=allocations), revision, action)

    def groups(self, basket):
        groups = {}
        for line in basket['lines'].values():
            if line['archived']:
                continue
            candidates = {c['offer']['snapshot_id']: c for c in line['candidates']}
            for allocation in line['allocations']:
                candidate = candidates[allocation['snapshot_id']]
                offer = candidate['offer']
                grouping = [offer['provider_id'], offer.get('connection_id'), line['request']['location'], offer['currency'],
                            offer['seller_id'] if offer['tier'] == 'p2p' else None,
                            line['line_id'] if offer['tier'] == 'p2p' else None]
                group_id = hashlib.sha256(json.dumps(grouping).encode()).hexdigest()[:24]
                group = groups.setdefault(group_id, dict(group_id=group_id, provider_id=offer['provider_id'],
                    tier=offer['tier'], location=line['request']['location'], currency='INR', items=[],
                    subtotal_paise=0, fee_paise=None, known_total_paise=None, pricing_complete=True, warnings=[], ready=True))
                group['items'].append(dict(line_id=line['line_id'], line_revision=line['revision'], **allocation))
                if not self.current_delivery(basket, offer):
                    group['ready'] = False
                    if 'Delivery address changed; search again' not in group['warnings']:
                        group['warnings'].append('Delivery address changed; search again')
                price = offer['unit_price_paise']
                if price is None:
                    group['pricing_complete'] = False
                else:
                    group['subtotal_paise'] += price * allocation['quantity']
                group.setdefault('_fees', []).append(offer['group_fee_paise'])
                group.setdefault('_minimums', []).append(offer.get('minimum_order_paise'))
                req = LineRequest.model_validate(line['request']).model_copy(update={'quantity': allocation['quantity']})
                group['ready'] &= evaluate(req, DiscoveryOffer.model_validate(offer), clock=self.clock,
                                          relevance=candidate['relevance']).eligibility == 'qualified'
        for group in groups.values():
            fees = group.pop('_fees')
            if None in fees or len(set(fees)) != 1:
                group['pricing_complete'] = False
                group['warnings'].append('Group fees are unknown or inconsistent')
            else:
                group['fee_paise'] = fees[0]
            minimums = group.pop('_minimums')
            if any(m is not None and group['subtotal_paise'] < m for m in minimums):
                group['ready'] = False
                group['warnings'].append('Minimum order is not met')
            if group['pricing_complete']:
                group['known_total_paise'] = group['subtotal_paise'] + group['fee_paise']
        totals = [g['known_total_paise'] for g in groups.values()]
        # A split line has one budget, not one full budget per allocation.
        for line in basket['lines'].values():
            cap = line['request']['budget_paise']
            related = [g for g in groups.values() if any(i['line_id'] == line['line_id'] for i in g['items'])]
            if cap is not None and related:
                line_cost = 0
                known = True
                candidates = {c['offer']['snapshot_id']: c['offer'] for c in line['candidates']}
                for allocation in line['allocations']:
                    price = candidates[allocation['snapshot_id']]['unit_price_paise']
                    if price is None:
                        known = False
                    else:
                        line_cost += price * allocation['quantity']
                for group in related:
                    if group['fee_paise'] is None:
                        known = False
                    else:
                        line_cost += group['fee_paise']
                if not known or line_cost > cap:
                    for group in related:
                        group['ready'] = False
                        group['warnings'].append('Line affordability is unverified or exceeds its budget')
        if basket['budget_paise'] is not None and (None in totals or sum(totals) > basket['budget_paise']):
            for group in groups.values():
                group['ready'] = False
                group['warnings'].append('Basket affordability is unverified or exceeds its budget')
        return list(groups.values())

    def read(self, owner):
        basket = self.repository.read(owner)
        basket.pop('commands', None)
        for operation in basket['operations'].values():
            operation.pop('lease_token', None)
        basket['groups'] = self.groups(basket)
        for line in basket['lines'].values():
            if line['allocations'] and any(not self.current_delivery(basket, c['offer']) or datetime.fromisoformat(c['offer']['expires_at']) <= self.clock()
                for c in line['candidates'] if c['offer']['snapshot_id'] in {a['snapshot_id'] for a in line['allocations']}):
                line['selection'] = 'stale'
                line['handoff'] = 'not_ready'
        basket.pop('provider_connections', None)
        return basket

    async def handoff(self, owner, key, revision, group_id):
        basket = self.repository.read(owner)
        payload = dict(command='handoff', group_id=group_id)
        # A retry must return its immutable prior result without calling providers again.
        if key in basket['commands']:
            return self._command(owner, key, payload, revision, lambda b: {})
        if basket['revision'] != revision:
            raise Conflict('Basket revision changed; reload before handoff')
        group = next((g for g in self.groups(basket) if g['group_id'] == group_id), None)
        if not group:
            raise KeyError('Group not found')
        refreshed = {}
        provider = self.coordinator.providers[group['provider_id']]
        for item in group['items']:
            line = line_at(basket, item['line_id'])
            candidate = next(c for c in line['candidates'] if c['offer']['snapshot_id'] == item['snapshot_id'])
            original = DiscoveryOffer.model_validate(candidate['offer'])
            request = LineRequest.model_validate(line['request']).model_copy(update={'quantity': item['quantity']})
            try:
                async with asyncio.timeout(self.coordinator.timeout):
                    offer = await provider.refresh(owner, request.public(), original)
            except (ProviderError, TimeoutError):
                raise Conflict('Offer revalidation unavailable; handoff was not issued') from None
            if (offer.provider_id, offer.connection_id, offer.product_id, offer.variant_id, offer.seller_id) != (
                    original.provider_id, original.connection_id, original.product_id, original.variant_id, original.seller_id):
                raise Conflict('Selected product identity changed')
            async with asyncio.timeout(self.coordinator.timeout):
                scores = await self.coordinator.matcher.score(request.public(), [offer])
            candidate = evaluate(request, offer, clock=self.clock, relevance=scores[0])
            if candidate.eligibility != 'qualified':
                raise Conflict('Selected offer is no longer qualified')
            # Keep selection identity stable; the immutable handoff records refreshed facts.
            candidate.offer.snapshot_id = item['snapshot_id']
            refreshed[item['snapshot_id']] = candidate.model_dump(mode='json')
        def action(current):
            for item in group['items']:
                line = line_at(current, item['line_id'])
                line['candidates'] = [refreshed.get(c['offer']['snapshot_id'], c) for c in line['candidates']]
            updated = next(g for g in self.groups(current) if g['group_id'] == group_id)
            if not updated['ready']:
                raise Conflict('Group requirements or basket budget are not satisfied')
            links = [c['offer']['handoff_url'] for c in refreshed.values() if c['offer']['handoff_url']]
            limitation = None if links else 'unsupported_direct_handoff: selected details only'
            snapshot = dict(handoff_id=identity(), group=updated, offers=list(refreshed.values()),
                issued_at=self.clock().isoformat(), links=links, limitation=limitation,
                status='handed_off', execution_status='unknown')
            current['handoffs'][snapshot['handoff_id']] = snapshot
            for item in group['items']:
                current['lines'][item['line_id']]['handoff'] = 'handed_off'
            emit(current, 'handoff.issued', handoff_id=snapshot['handoff_id'], group_id=group_id)
            return snapshot
        return self._command(owner, key, payload, revision, action)
