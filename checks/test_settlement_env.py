"""Settlement selection: the MockLedger unless SCOUT_SETTLEMENT=stripe."""
import pytest

from marketplace.settlement import MockLedger, settlement_from_env


def test_default_and_explicit_mock_use_the_mock_ledger():
    assert isinstance(settlement_from_env({}), MockLedger)
    assert isinstance(settlement_from_env({'SCOUT_SETTLEMENT': 'mock'}), MockLedger)


def test_stripe_is_ignored_under_pytest_and_unknown_kinds_are_refused():
    assert isinstance(settlement_from_env({'SCOUT_SETTLEMENT': 'stripe', 'PYTEST_CURRENT_TEST': 'x'}), MockLedger)
    with pytest.raises(ValueError):
        settlement_from_env({'SCOUT_SETTLEMENT': 'hedera'})
