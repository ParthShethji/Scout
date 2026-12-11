import inspect
import os
from decimal import Decimal

import pytest
from pydantic import BaseModel, ValidationError

from marketplace.core import contracts
from marketplace.core.contracts import (
    AgentPayment, Cart, CartItem, PlanLine, ProviderError, TaskPlan, TasteSuggestion, paise_to_cents)


def test_paise_to_cents_rounds_half_up_min_one():
    assert paise_to_cents(205000, Decimal('85')) == 2412
    assert paise_to_cents(1, Decimal('85')) == 1
    assert paise_to_cents(85 * 5 + 42, Decimal('85')) == 5  # 5.49 -> 5
    assert paise_to_cents(170 + 43, Decimal('85')) == 3  # 2.5059 -> 3
    assert paise_to_cents(425, Decimal('85')) == 5
    assert paise_to_cents(127, Decimal('85')) == 1  # 1.49 -> 1
    assert paise_to_cents(128, Decimal('85')) == 2  # 1.506 -> 2
    assert paise_to_cents(0, Decimal('85')) == 1


def _line(**kw):
    base = dict(line_id='l1', phrase='milk', tier='quick', quantity=1)
    base.update(kw)
    return PlanLine(**base)


def test_plan_line_rejects_bad_tier_and_quantity():
    assert _line().hard_constraints == {}
    with pytest.raises(ValidationError):
        _line(tier='crypto')
    for q in (0, 51):
        with pytest.raises(ValidationError):
            _line(quantity=q)


def test_cart_items_forbid_extra_fields():
    models = [m for _, m in inspect.getmembers(contracts, inspect.isclass)
              if issubclass(m, BaseModel) and m.__module__ == contracts.__name__]
    assert {m.__name__ for m in models} >= {'PlanLine', 'TaskPlan', 'CartItem', 'Cart', 'AgentPayment', 'TasteSuggestion'}
    for m in models:
        assert m.model_config.get('extra') == 'forbid', m.__name__
    with pytest.raises(ValidationError):
        CartItem(provider='p', product_id='1', variant_id=None, title='t', unit_price_paise=1, quantity=1,
                 merchant='m', surprise=1)


def test_provider_error_codes():
    for code in ('reconnect_required', 'schema_incompatible', 'unavailable'):
        assert ProviderError(code).code == code
    with pytest.raises(ValueError):
        ProviderError('boom')


def test_models_construct():
    TaskPlan(task_id='t', buyer_id='b', request_text='r', lines=[_line()], planner='template')
    Cart(provider='p', items=[], subtotal_paise=0, content_hash='h')
    AgentPayment(payment_intent_id='pi', approval_id='a', merchant='m', merchant_account_id=None,
                 amount_cents=1, amount_paise=85, fee_cents=0, status='succeeded')
    with pytest.raises(ValidationError):
        TasteSuggestion(category='c', kind='nope', value='v', evidence='e')


def test_migration_002_creates_stripe_tables_and_columns():
    from marketplace.db import isolated_database  # importing loads .env
    if not os.environ.get('DATABASE_URL'):
        pytest.skip('needs DATABASE_URL')
    with isolated_database() as db:
        with db.connect() as raw:
            cols = {(r['table_name'], r['column_name']) for r in raw.execute(
                'SELECT table_name, column_name FROM information_schema.columns WHERE table_schema=%s', (db.schema,))}
        assert ('buyer_agents', 'stripe_customer_id') in cols
        assert ('agents', 'stripe_account_id') in cols
        assert {'kind', 'key', 'object_id', 'payload', 'created_at'} <= {c for t, c in cols if t == 'stripe_objects'}
        assert {'payment_intent_id', 'approval_id', 'refunded_at', 'fee_cents'} <= {c for t, c in cols if t == 'agent_payments'}
