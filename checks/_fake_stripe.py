"""Recording fake for stripe.StripeClient (v1 resources), reused by Lane S tests."""
from __future__ import annotations

import stripe

_PREFIX = {'accounts': 'acct', 'payment_intents': 'pi', 'refunds': 're', 'customers': 'cus'}


class _Resource:
    def __init__(self, fake, name):
        self._fake, self._name, self._n, self.objs = fake, name, 0, {}

    def create(self, params=None, options=None):
        key = (options or {}).get('idempotency_key')
        cache = self._fake.idem.setdefault(self._name, {})
        self._fake.calls.append((self._name, 'create', params, options))
        if key and key in cache:
            return cache[key]
        if self._name == 'payment_intents' and (params or {}).get('payment_method') == 'pm_card_chargeDeclined':
            raise stripe.CardError(
                'Your card was declined.', 'payment_method', 'card_declined',
                json_body={'error': {'type': 'card_error', 'code': 'card_declined', 'decline_code': 'generic_decline',
                                     'payment_intent': {'id': 'pi_fake_declined'}}})
        if self._name == 'payment_intents' and self._fake.conflicts > 0:
            self._fake.conflicts -= 1
            if self._fake.conflict_as_409:
                raise stripe.StripeError('A request with this key is still in flight', http_status=409)
            raise stripe.IdempotencyError('Keys for idempotent requests can only be used once in flight.')
        self._n += 1
        obj = {'id': f'{_PREFIX.get(self._name, self._name[:3])}_fake{self._n}', **(params or {})}
        if self._name == 'payment_intents':
            obj['status'] = self._fake.intent_status
        if key:
            cache[key] = obj
        self.objs[obj['id']] = obj
        return obj

    def retrieve(self, obj_id, params=None, options=None):
        self._fake.calls.append((self._name, 'retrieve', obj_id, None))
        obj = dict(self.objs[obj_id])
        obj['status'] = self._fake.retrieve_status.get(obj_id, obj.get('status'))
        return obj

    def cancel(self, obj_id, params=None, options=None):
        self._fake.calls.append((self._name, 'cancel', obj_id, None))
        self.objs[obj_id]['status'] = 'canceled'
        return self.objs[obj_id]


class _Customers(_Resource):
    def retrieve(self, customer_id, params=None, options=None):
        self._fake.calls.append(('customers', 'retrieve', customer_id, None))
        pm = self._fake.payment_methods.get(customer_id, 'pm_card_visa')
        return {'id': customer_id, 'invoice_settings': {'default_payment_method': pm}}


class _V1:
    def __init__(self, fake):
        self.accounts = _Resource(fake, 'accounts')
        self.payment_intents = _Resource(fake, 'payment_intents')
        self.refunds = _Resource(fake, 'refunds')
        self.customers = _Customers(fake, 'customers')


class FakeStripe:
    def __init__(self):
        self.calls, self.idem = [], {}
        self.payment_methods = {}  # customer_id -> default payment method (default pm_card_visa)
        self.intent_status, self.conflicts = 'succeeded', 0
        self.conflict_as_409 = False
        self.retrieve_status = {}  # pi id -> status returned by retrieve (simulates later state)
        self.v1 = _V1(self)

    def calls_for(self, name, op='create'):
        return [c for c in self.calls if c[0] == name and c[1] == op]
