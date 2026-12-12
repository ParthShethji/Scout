"""The product app (SCOUT_TASK_FLOW=v2) builds onboarding with the sandbox Stripe card setup and the taste agent.
Without the flag (every test), onboarding stays unconfigured: no Stripe client is ever built from .env."""
import pytest

from marketplace.onboarding_api import product_onboarding_service
from marketplace.payments.billing import StripePaymentSetup


def test_v2_flow_wires_stripe_card_setup_and_taste_agent():
    env = {'SCOUT_TASK_FLOW': 'v2', 'STRIPE_SECRET_KEY': 'sk_test_' + 'x' * 24, 'GROQ_API_KEY': 'gsk_' + 'y' * 52}
    service = product_onboarding_service(object(), env)
    assert isinstance(service.payment_setup_impl, StripePaymentSetup)
    assert service.taste_proposer is not None and service.llm is not None


def test_without_v2_flow_onboarding_has_no_stripe():
    service = product_onboarding_service(object(), {'STRIPE_SECRET_KEY': 'sk_test_' + 'x' * 24})
    assert service.payment_setup_impl is None


def test_v2_flow_refuses_a_live_key():
    with pytest.raises(RuntimeError):
        product_onboarding_service(object(), {'SCOUT_TASK_FLOW': 'v2', 'STRIPE_SECRET_KEY': 'sk_live_' + 'x' * 24})
