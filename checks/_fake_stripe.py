"""Recording fake for stripe.StripeClient, reused by Lane S tests."""
from __future__ import annotations


_PREFIX = {'accounts': 'acct'}


class _Resource:
    def __init__(self, fake, name):
        self._fake, self._name, self._n = fake, name, 0

    def create(self, params=None, options=None):
        key = (options or {}).get('idempotency_key')
        cache = self._fake.idem.setdefault(self._name, {})
        if key and key in cache:
            self._fake.calls.append((self._name, 'create', params, options))
            return cache[key]
        self._n += 1
        obj = {'id': f'{_PREFIX.get(self._name, self._name[:3])}_fake{self._n}', **(params or {})}
        if key:
            cache[key] = obj
        self._fake.calls.append((self._name, 'create', params, options))
        return obj


class FakeStripe:
    def __init__(self):
        self.calls, self.idem = [], {}
        self.accounts = _Resource(self, 'accounts')
