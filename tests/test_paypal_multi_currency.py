"""Multi-currency: ECB rates, presentment conversion, and the PayPal / Stripe (cards, Google Pay) charges."""

import hashlib
import hmac
import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.core.currencies import format_decimal, quantize, to_minor_units
from app.plugins.paypal.checkout import PayPalCheckoutService
from app.plugins.paypal.finalizer import PayPalOrderFinalizer
from app.plugins.paypal.reconciliation import verify_capture
from app.plugins.paypal.schemas import CapturePayPalOrderRequest, CreatePayPalOrderRequest
from app.plugins.paypal.service import format_paypal_amount
from app.plugins.stripe.checkout import StripeCheckoutService
from app.plugins.stripe.client import (
    StripeClient,
    StripeSignatureError,
    _flatten,
    stripe_unit_amount,
)
from app.plugins.stripe.errors import StripeCheckoutError, StripeSessionForbiddenError
from app.plugins.stripe.finalizer import StripeOrderFinalizer
from app.plugins.stripe.reconciliation import verify_paid_session
from app.plugins.stripe.schemas import ConfirmStripeSessionRequest, CreateStripeSessionRequest
from app.plugins.stripe.webhooks import StripeWebhookHandler
from app.schemas.order import CreateOrderPayload
from app.schemas.settings import StoreSettingsUpdatePayload
from app.services.checkout import CheckoutQuote, QuotedLine
from app.services.checkout.payment_terms import OrderPaymentTerms
from app.services.currency import (
    CachedExchangeRateProvider,
    ExchangeRateTable,
    PresentmentCurrencyPolicy,
)
from app.services.currency.rates import parse_ecb_xml

ECB_XML = """<?xml version="1.0" encoding="UTF-8"?>
<gesmes:Envelope xmlns:gesmes="http://www.gesmes.org/xml/2002-08-01" xmlns="http://www.ecb.int/vocabulary/2002-08-01/eurofxref">
  <gesmes:subject>Reference rates</gesmes:subject>
  <Cube><Cube time="2026-11-24">
    <Cube currency="USD" rate="1.0850"/><Cube currency="JPY" rate="162.50"/>
    <Cube currency="GBP" rate="0.8400"/><Cube currency="HUF" rate="395.12"/>
    <Cube currency="ISK" rate="150.10"/><Cube currency="CHF" rate="0.9400"/>
  </Cube></Cube>
</gesmes:Envelope>"""


class FixedRates:
    def __init__(self, table=None):
        self.table = table if table is not None else parse_ecb_xml(ECB_XML)

    def current(self):
        return self.table


def _policy(base="EUR", enabled=("USD", "JPY", "GBP", "HUF", "ISK", "CHF", "EUR"), rates=None):
    return PresentmentCurrencyPolicy(base, enabled, rates or FixedRates())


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


def test_paypal_session_charges_customer_currency_and_snapshots_base():
    svc, client, transactions, _ = _paypal()
    result = svc.create_order(CreatePayPalOrderRequest(currency="USD", items=[]), 7, "/r", "/c")
    assert client.create_order.call_args.kwargs["currency"] == "USD"
    assert client.create_order.call_args.kwargs["amount"] == pytest.approx(32.55)
    tx = transactions.add.call_args[0][0]
    assert (tx.currency, tx.amount, tx.base_currency, tx.base_amount) == ("USD", 32.55, "EUR", 30.0)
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
    svc, client, *_ = _paypal(policy=_policy(enabled=("ISK",)))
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


# ---- Stripe ----------------------------------------------------------------------



def _signed(secret, body, ts):
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"




def _stripe_tx(**kw):
    base = dict(session_id="cs_1", user_id=7, amount=32.55, currency="USD", base_amount=30.0, base_currency="EUR",
                exchange_rate=1.085, payment_method="Google Pay (Stripe)", status="CREATED",
                cart_items=[{"product_id": 1, "quantity": 1, "variant_id": 5}], shipping_info={},
                discount_codes=[], customer_notes=None, payment_intent_id=None, order_id=None)
    base.update(kw)
    return SimpleNamespace(**base)


def _paid_session(**kw):
    base = {"id": "cs_1", "status": "complete", "payment_status": "paid", "amount_total": 3255, "currency": "usd",
            "payment_intent": "pi_1"}
    base.update(kw)
    return base




def _stripe(order_total=30.0, tx=None, configured=True, policy=None):
    client = MagicMock(is_configured=configured, environment="test")
    client.create_checkout_session.return_value = {"id": "cs_1", "url": "https://checkout.stripe.com/c/cs_1"}
    client.retrieve_checkout_session.return_value = _paid_session()
    sessions = MagicMock()
    sessions.lock.side_effect = lambda t: t
    sessions.get_by_session_id.return_value = tx
    quoter = MagicMock()
    quoter.quote.return_value = _quote()
    orders = MagicMock()
    orders.create_order.return_value = SimpleNamespace(id=9, order_number="ORD-9", total_amount=order_total)
    finalizer = StripeOrderFinalizer(sessions, orders, order_lookup=lambda _id: None,
                                     order_by_payment_reference=lambda _ref: None, environment="test")
    svc = StripeCheckoutService(client, sessions, quoter, policy or _policy(), finalizer, store_name="Zen",
                                allow_simulation=True)
    return svc, client, sessions, orders


def _session_request(**kw):
    base = dict(items=[{"product_id": 1, "quantity": 1}], currency="USD", wallet="google_pay")
    base.update(kw)
    return CreateStripeSessionRequest(**base)














# ---- public endpoint -------------------------------------------------------------

