"""Regression tests for the December 2026 assessment on the PayPal plugin."""

from types import SimpleNamespace

import pytest


def _capture(value):
    return {"id": "CAP-1", "status": "COMPLETED", "amount": {"value": value, "currency_code": "EUR"}}


def _tx(amount):
    return SimpleNamespace(paypal_order_id="O-1", amount=amount, currency="EUR")


@pytest.mark.parametrize("value,amount", [("10.00", 10.0), ("10.1", 10.1), ("0.30", 0.1 + 0.2), ("100", 100.0)])
def test_equal_amounts_reconcile(value, amount):
    from app.plugins.paypal.reconciliation import verify_capture
    assert verify_capture(_capture(value), _tx(amount)) == "CAP-1"


@pytest.mark.parametrize("value", ["9.99", "10.01", "NaN", "Infinity", "ten", None, ""])
def test_any_other_amount_is_refused(value):
    from app.plugins.paypal.errors import PayPalCheckoutError
    from app.plugins.paypal.reconciliation import verify_capture
    with pytest.raises(PayPalCheckoutError, match="Amount reconciliation"):
        verify_capture(_capture(value), _tx(10.0))


def test_capture_requires_a_confirmed_email_before_taking_money():
    from app.plugins.paypal.router import capture_paypal_order
    from app.services.auth.email_verification import EmailNotVerifiedError

    calls = []
    checkout = SimpleNamespace(capture_order=lambda *args: calls.append(args))
    policy = SimpleNamespace(assert_purchases_enabled=lambda: None)
    customer = SimpleNamespace(role="customer", email_verified=False)
    with pytest.raises(EmailNotVerifiedError):
        capture_paypal_order(payload=None, current_user=customer, checkout=checkout, purchasing_policy=policy)
    assert calls == []
