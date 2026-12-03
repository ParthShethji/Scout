from __future__ import annotations

import asyncio
import time
import math

from .contracts import Assessment, Attempt, LineResult, now
from .eligibility import evaluate
from .providers import ProviderError
from .matching import LexicalMatcher


class Coordinator:
    """Code controls source order and stopping; providers receive no private budgets."""

    def __init__(self, providers, *, timeout=10, deadline=60, clock=now, matcher=None):
        self.providers = {p.provider_id: p for p in providers}
        if len(self.providers) != len(providers):
            raise ValueError('Duplicate provider identity')
        self.timeout, self.deadline, self.clock = timeout, deadline, clock
        self.matcher = matcher or LexicalMatcher()
        self._semaphores = {}

    async def _search(self, provider, owner, request, deadline):
        started, calls = time.monotonic(), 0
        # Include the loop: smoke clients may call asyncio.run repeatedly.
        key = (asyncio.get_running_loop(), provider.provider_id, owner)
        semaphore = self._semaphores.setdefault(key, asyncio.Semaphore(provider.concurrency))
        status, offers = 'incomplete', []
        for retry in range(2):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                status = 'deadline'
                break
            try:
                async with asyncio.timeout(min(self.timeout, remaining)):
                    async with semaphore:
                        calls += 1
                        offers = await provider.search(owner, request.public())
                if any(o.provider_id != provider.provider_id or o.tier != provider.tier for o in offers):
                    raise ProviderError('schema_incompatible')
                status = 'searched'
                break
            except (TimeoutError, ConnectionError):
                status = 'timeout'
            except ProviderError as exc:
                status = exc.code
                if not exc.transient:
                    break
            except Exception:
                # Never put provider exception text or credentials in ordinary events.
                status = 'provider_error'
                break
        return offers, Attempt(provider_id=provider.provider_id, tier=provider.tier,
            status=status, calls=calls, elapsed_ms=(time.monotonic() - started) * 1000)

    async def discover(self, owner, request, *, cursor=0, compare=False, progress=None):
        started = time.monotonic()
        deadline = started + self.deadline
        result = LineResult(status='incomplete', cursor=cursor, assessments=[Assessment(
            stage='interpretation', method='structured-v1', outcome='normalized', unresolved=request.unresolved)])
        coverage_missing = False
        searched = False
        allowed = request.sources.providers
        unknown = set(allowed) - set(self.providers)
        if unknown:
            coverage_missing = True
            result.warnings.append('Unknown requested providers: ' + ', '.join(sorted(unknown)))
        for index in range(cursor, len(request.sources.tiers)):
            tier = request.sources.tiers[index]
            providers = [p for p in self.providers.values() if p.tier == tier and (not allowed or p.provider_id in allowed)]
            if not providers:
                result.attempts.append(Attempt(provider_id='none', tier=tier, status='unconfigured'))
                result.cursor = index + 1
                continue
            outcomes = await asyncio.gather(*(self._search(p, owner, request, deadline) for p in providers))
            for offers, attempt in outcomes:
                result.attempts.append(attempt)
                searched |= attempt.status == 'searched'
                coverage_missing |= attempt.status not in {'searched', 'unsupported_condition', 'unsupported_location'}
                remaining = deadline - time.monotonic()
                try:
                    async with asyncio.timeout(max(.001, remaining)):
                        scores = await self.matcher.score(request.public(), offers)
                    if len(scores) != len(offers) or any(not math.isfinite(s) for s in scores):
                        raise ValueError('Invalid matching scores')
                except Exception:
                    result.warnings.append('Matching unavailable; relevance remains unverified')
                    coverage_missing = True
                    continue
                for offer, relevance in zip(offers, scores):
                    # Clamp freshness even if a provider gives an excessively long expiry.
                    from datetime import timedelta
                    offer.expires_at = min(offer.expires_at, offer.observed_at + timedelta(seconds=60))
                    candidate = evaluate(request, offer, clock=self.clock, relevance=relevance)
                    if candidate.eligibility != 'rejected':
                        result.candidates.append(candidate)
            result.cursor = index + 1
            qualified = any(c.eligibility == 'qualified' for c in result.candidates)
            result.status = 'matched' if qualified else 'incomplete'
            if progress:
                await progress(result.model_copy(deep=True))
            if qualified and not (compare or request.sources.compare):
                break
            if time.monotonic() >= deadline:
                coverage_missing = True
                break
        result.candidates.sort(key=lambda c: (c.eligibility != 'qualified', -c.relevance, len(c.missing_features), c.offer.product_id))
        if any(c.eligibility == 'qualified' for c in result.candidates):
            result.status = 'matched'
        elif coverage_missing or not searched:
            result.status = 'incomplete'
        elif result.candidates:
            result.status = 'provisional'
        else:
            result.status = 'no_match'
        elapsed = (time.monotonic() - started) * 1000
        result.assessments.extend([
            Assessment(stage='retrieval', method='provider-evidence-v1', outcome=result.status,
                       evidence=[a.provider_id + ':' + a.status for a in result.attempts], elapsed_ms=elapsed),
            Assessment(stage='matching', method=self.matcher.name, outcome='scored',
                       scores={c.offer.snapshot_id: c.relevance for c in result.candidates}),
            Assessment(stage='eligibility', method='fixed-requirements-v1', outcome=result.status,
                       evidence=[c.offer.snapshot_id for c in result.candidates]),
            Assessment(stage='ranking', method='eligibility-relevance-features-v1', outcome='ordered')])
        return result
