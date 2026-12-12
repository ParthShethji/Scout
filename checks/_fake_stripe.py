"""Recording fake for stripe.StripeClient (v1 resources), reused by Lane S tests."""
from __future__ import annotations

import stripe

_PREFIX = {'accounts': 'acct', 'payment_intents': 'pi', 'refunds': 're', 'customers': 'cus', 'setup_intents': 'seti',
           'meters': 'mtr', 'prices': 'price', 'sessions': 'cs', 'account_links': 'al'}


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
        if self._name == 'payment_intents' and self._fake.create_error is not None:
            raise self._fake.create_error
        if self._name == 'payment_intents' and self._fake.conflicts > 0:
            self._fake.conflicts -= 1
            if self._fake.conflict_as_409:
                raise stripe.StripeError('A request with this key is still in flight', http_status=409)
            raise stripe.IdempotencyError('Keys for idempotent requests can only be used once in flight.')
        self._n += 1
        obj = {'id': f'{_PREFIX.get(self._name, self._name[:3])}_fake{self._n}', **(params or {})}
        if self._name == 'payment_intents':
            obj['status'] = self._fake.intent_status
        if self._name == 'setup_intents':
            obj['client_secret'] = f"{obj['id']}_secret_fake"
        if self._name == 'sessions':
            obj['url'] = f"https://checkout.stripe.test/{obj['id']}"
        if self._name == 'account_links':
            obj['url'] = f"https://connect.stripe.test/setup/{obj['id']}"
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

    def confirm(self, obj_id, params=None, options=None):
        self._fake.calls.append((self._name, 'confirm', obj_id, params))
        self.objs[obj_id]['status'] = self._fake.confirm_status
        self._fake.retrieve_status.pop(obj_id, None)
        return dict(self.objs[obj_id])

    def list(self, params=None, options=None):
        self._fake.calls.append((self._name, 'list', params, None))
        customer = (params or {}).get('customer')
        return {'data': [dict(o) for o in self.objs.values() if customer in (None, o.get('customer'))], 'has_more': False}


class _Listable(_Resource):
    def list(self, params=None, options=None):
        self._fake.calls.append((self._name, 'list', params, None))
        params = params or {}
        items = list(self.objs.values())
        keys = params.get('lookup_keys')
        if keys:
            items = [o for o in items if o.get('lookup_key') in keys]
        return {'data': items, 'has_more': False}


class _MeterEvents:
    def __init__(self, fake):
        self._fake = fake

    def create(self, params=None, options=None):
        self._fake.calls.append(('meter_events', 'create', params, options))
        return {'object': 'billing.meter_event', **(params or {})}


class _Billing:
    def __init__(self, fake):
        self.meters = _Listable(fake, 'meters')
        self.meter_events = _MeterEvents(fake)


class _Checkout:
    def __init__(self, fake):
        self.sessions = _Resource(fake, 'sessions')


class _Customers(_Resource):
    def retrieve(self, customer_id, params=None, options=None):
        self._fake.calls.append(('customers', 'retrieve', customer_id, None))
        pm = self._fake.payment_methods.get(customer_id, 'pm_card_visa')
        return {'id': customer_id, 'invoice_settings': {'default_payment_method': pm},
                **self._fake.customer_details.get(customer_id, {})}

    def update(self, customer_id, params=None, options=None):
        self._fake.calls.append(('customers', 'update', params, options))
        params = params or {}
        if 'invoice_settings' in params:
            self._fake.payment_methods[customer_id] = (params['invoice_settings'] or {}).get('default_payment_method')
        details = {k: params[k] for k in ('name', 'address') if k in params}
        if details:
            self._fake.customer_details.setdefault(customer_id, {}).update(details)
        return {'id': customer_id}


class _PaymentMethods:
    def __init__(self, fake):
        self._fake = fake

    def retrieve(self, pm_id, params=None, options=None):
        self._fake.calls.append(('payment_methods', 'retrieve', pm_id, None))
        return {'id': pm_id, 'type': 'card', 'billing_details': self._fake.card_billing.get(pm_id, {})}

    def update(self, pm_id, params=None, options=None):
        self._fake.calls.append(('payment_methods', 'update', params, pm_id))
        self._fake.card_billing[pm_id] = (params or {}).get('billing_details') or {}
        return {'id': pm_id}

    def list(self, params=None, options=None):
        self._fake.calls.append(('payment_methods', 'list', params, None))
        pm = self._fake.attached_pms.get((params or {}).get('customer'))
        return {'data': [{'id': pm, 'type': 'card'}] if pm else [], 'has_more': False}


class _SetupIntents(_Listable):
    def list(self, params=None, options=None):
        self._fake.calls.append(('setup_intents', 'list', params, None))
        pm = self._fake.succeeded_setup.get((params or {}).get('customer'))
        return {'data': [{'id': 'seti_done', 'status': 'succeeded', 'payment_method': pm}] if pm else [], 'has_more': False}


class _V1:
    def __init__(self, fake):
        self.accounts = _Resource(fake, 'accounts')
        self.account_links = _Resource(fake, 'account_links')
        self.payment_intents = _Resource(fake, 'payment_intents')
        self.refunds = _Resource(fake, 'refunds')
        self.customers = _Customers(fake, 'customers')
        self.setup_intents = _SetupIntents(fake, 'setup_intents')
        self.payment_methods = _PaymentMethods(fake)
        self.prices = _Listable(fake, 'prices')
        self.billing = _Billing(fake)
        self.checkout = _Checkout(fake)


class FakeStripe:
    def __init__(self):
        self.calls, self.idem = [], {}
        self.attached_pms, self.succeeded_setup = {}, {}  # customer_id -> pm id
        self.payment_methods = {}  # customer_id -> default payment method (default pm_card_visa)
        self.intent_status, self.conflicts = 'succeeded', 0
        self.conflict_as_409 = False
        self.create_error = None
        self.customer_details = {}  # customer_id -> {'name', 'address'}
        self.card_billing = {}  # pm id -> billing_details
        self.confirm_status = 'succeeded'  # status after payment_intents.confirm  # an exception PaymentIntent create raises (e.g. Stripe refusing the charge outright)
        self.retrieve_status = {}  # pi id -> status returned by retrieve (simulates later state)
        self.v1 = _V1(self)

    def calls_for(self, name, op='create'):
        return [c for c in self.calls if c[0] == name and c[1] == op]
