"""Multi-currency: ECB rates, presentment conversion, and the PayPal / Stripe (cards, Google Pay) charges."""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.plugins.paypal.checkout import PayPalCheckoutService, _BaseCurrencyOnly
from app.plugins.paypal.finalizer import PayPalOrderFinalizer
from app.plugins.paypal.reconciliation import verify_capture
from app.plugins.paypal.schemas import CapturePayPalOrderRequest, CreatePayPalOrderRequest
from app.plugins.paypal.service import format_paypal_amount
from app.services.checkout import CheckoutQuote, QuotedLine


def _policy(base="EUR"):
    return _BaseCurrencyOnly(base)


# ---- currency registry -----------------------------------------------------------



# ---- exchange rates --------------------------------------------------------------





# ---- presentment policy ----------------------------------------------------------











# ---- settings --------------------------------------------------------------------







# ---- PayPal ----------------------------------------------------------------------

def _quote(total=30.0):
    line = QuotedLine(1, "Tee", 1, 5, "Std", None, total, total)
    return CheckoutQuote([line], subtotal=total, discount_amount=0.0, shipping_fee=0.0)


def _paypal(order_total=30.0, policy=None, configured=True):
    client = MagicMock(is_configured=configured, environment="sandbox")
    client.create_order.return_value = {"id": "PP1", "status": "CREATED", "links": [{"rel": "approve", "href": "https://pp/approve"}]}
    transactions = MagicMock()
    transactions.lock.side_effect = lambda t: t
    quoter = MagicMock()
    quoter.quote.return_value = _quote()
    orders = MagicMock()
    orders.create_order.return_value = SimpleNamespace(id=9, order_number="ORD-1", total_amount=order_total, payment_method="PayPal")
    finalizer = PayPalOrderFinalizer(transactions, orders, order_lookup=lambda _id: None,
                                     order_by_payment_reference=lambda _ref: None, environment="sandbox")
    svc = PayPalCheckoutService(client, transactions, quoter, finalizer, currency="EUR",
                                allow_simulation=True, clock=lambda: 1.0, charges=policy or _policy())
    return svc, client, transactions, orders


def test_paypal_amount_formatting_per_currency():
    assert format_paypal_amount(Decimal("12.5"), "EUR") == "12.50"
    assert format_paypal_amount(Decimal("3951.20"), "HUF") == "3951"
    assert format_paypal_amount(1625, "JPY") == "1625"


def test_paypal_session_charges_store_currency_and_snapshots_base():
    svc, client, transactions, _ = _paypal(policy=_policy("USD"))
    result = svc.create_order(CreatePayPalOrderRequest(currency="USD", items=[]), 7, "/r", "/c")
    assert client.create_order.call_args.kwargs["currency"] == "USD"
    assert client.create_order.call_args.kwargs["amount"] == pytest.approx(30.0)
    tx = transactions.add.call_args[0][0]
    assert (tx.currency, tx.amount, tx.base_currency, tx.base_amount) == ("USD", 30.0, "USD", 30.0)
    assert result["currency"] == "USD" and result["base_amount"] == 30.0


def test_paypal_order_quotes_and_keeps_the_vat_countries():
    """The countries decide the VAT (OSS, exports): the amount charged and the order placed must use them."""
    svc, _client, transactions, _ = _paypal()
    request = CreatePayPalOrderRequest(items=[], shipping_country="ch", billing_country="DE", billing_same_as_shipping=False)
    svc.create_order(request, 7, "/r", "/c")
    kwargs = svc._quoter.quote.call_args.kwargs
    assert (kwargs["shipping_country"], kwargs["billing_country"]) == ("CH", "DE")
    info = transactions.add.call_args[0][0].shipping_info
    assert (info["shipping_country"], info["billing_country"]) == ("CH", "DE")
    with pytest.raises(ValueError):
        CreatePayPalOrderRequest(items=[], shipping_country="Switzerland")


def test_paypal_unsupported_currency_is_charged_in_base():
    svc, client, *_ = _paypal(policy=_policy("EUR"))
    svc.create_order(CreatePayPalOrderRequest(currency="ISK", items=[]), 7, "/r", "/c")  # PayPal has no ISK
    assert client.create_order.call_args.kwargs["currency"] == "EUR"


def test_paypal_converted_capture_reconciles_and_order_records_charge():
    tx = SimpleNamespace(paypal_order_id="PP1", user_id=7, amount=32.55, currency="USD", base_amount=30.0,
                         base_currency="EUR", exchange_rate=1.085, status="CREATED", capture_id=None, order_id=None,
                         cart_items=[{"product_id": 1, "quantity": 1, "variant_id": 5}], shipping_info={},
                         discount_codes=[], customer_notes=None, is_pay_in_3=False)
    svc, client, transactions, orders = _paypal(order_total=30.0)
    transactions.get_by_paypal_order_id.return_value = tx
    client.capture_order.return_value = {"status": "COMPLETED", "purchase_units": [{"payments": {"captures": [
        {"id": "CAP1", "status": "COMPLETED", "amount": {"value": "32.55", "currency_code": "USD"}}]}}]}

    result = svc.capture_order(CapturePayPalOrderRequest(paypal_order_id="PP1"), SimpleNamespace(id=7))
    assert result["order_number"] == "ORD-1"
    payload = orders.create_order.call_args.kwargs["payload"]
    assert (payload.charge.currency, payload.charge.amount, payload.charge.base_currency) == ("USD", 32.55, "EUR")
    # The base-currency order total matches the base snapshot: the order is released for fulfilment.
    orders.update_status.assert_called_once()


def test_paypal_capture_in_wrong_currency_is_rejected():
    tx = SimpleNamespace(paypal_order_id="PP1", amount=32.55, currency="USD")
    with pytest.raises(Exception, match="Currency reconciliation"):
        verify_capture({"id": "C", "status": "COMPLETED", "amount": {"value": "32.55", "currency_code": "EUR"}}, tx)

