"""SRP/DIP: the cart quote is gateway-agnostic; PayPal checkout rules live in a service, not the router."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.core.exceptions import AuthenticationFailedError, DomainValidationError
from app.plugins.paypal.checkout import PayPalCheckoutService
from app.plugins.paypal.finalizer import PayPalOrderFinalizer
from app.plugins.paypal.errors import PayPalCheckoutError, PayPalSessionForbiddenError
from app.plugins.paypal.schemas import CapturePayPalOrderRequest, CreatePayPalOrderRequest
from app.plugins.paypal.webhooks import PayPalWebhookHandler
from app.services.checkout import CheckoutQuote, CheckoutQuoteService, QuotedLine


# ---- CheckoutQuoteService -----------------------------------------------------

def _product(active=True):
    variant = SimpleNamespace(id=5, name="Std", price=None, stock=10, weight=None, volume=None, sku=None)
    return SimpleNamespace(id=1, name="Tee", is_active=active, price=20.0, stock=10, weight=1.0,
                           volume=0.0, variants=[variant], sku=None), variant


def _quoter(product, variant, discount=0.0, shipping=5.0):
    sizes = MagicMock()
    sizes.resolve.return_value = None
    shipping_calc = MagicMock()
    shipping_calc.calculate_shipping_cost.return_value = SimpleNamespace(shipping_cost=shipping)
    return CheckoutQuoteService(
        product_lookup=lambda pid: product if product and pid == product.id else None,
        variant_lookup=lambda vid, pid: variant,
        sizes=sizes,
        discount_estimator=lambda codes, subtotal: discount,
        shipping_calculator=shipping_calc,
    ), shipping_calc


def _item(**kw):
    base = dict(product_id=1, variant_id=None, quantity=2, size_value=None, variant_name=None)
    base.update(kw)
    return SimpleNamespace(**base)






# ---- PayPalCheckoutService ----------------------------------------------------

def _quote(total=30.0):
    line = QuotedLine(1, "Tee", 1, 5, "Std", None, total, total)
    return CheckoutQuote([line], subtotal=total, discount_amount=0.0, shipping_fee=0.0)


def _service(configured=False, allow_simulation=True, tx=None, order_total=30.0):
    client = MagicMock(is_configured=configured, environment="sandbox")
    transactions = MagicMock()
    transactions.get_by_paypal_order_id.return_value = tx
    quoter = MagicMock()
    quoter.quote.return_value = _quote()
    transactions.lock.side_effect = lambda t: t
    orders = MagicMock()
    orders.create_order.return_value = SimpleNamespace(id=9, order_number="ORD-1", total_amount=order_total, payment_method="PayPal")
    finalizer = PayPalOrderFinalizer(transactions, orders, order_lookup=lambda _id: None,
                                     order_by_payment_reference=lambda _ref: None, environment="sandbox")
    svc = PayPalCheckoutService(client, transactions, quoter, finalizer,
                                currency="eur", allow_simulation=allow_simulation, clock=lambda: 1.0)
    return svc, client, transactions, orders


def _tx(**kw):
    base = dict(paypal_order_id="PP1", user_id=None, amount=30.0, currency="EUR", status="CREATED",
                cart_items=[{"product_id": 1, "quantity": 1, "variant_id": 5}], shipping_info={},
                discount_codes=[], customer_notes=None, is_pay_in_3=False, capture_id=None, order_id=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_create_simulated_session_snapshots_cart_in_store_currency():
    svc, _, transactions, _ = _service()
    result = svc.create_order(CreatePayPalOrderRequest(currency="JPY", items=[]), 7, "/r", "/c")
    assert result["order_id"] == "sim_order_1000" and result["currency"] == "EUR" and result["is_simulated"]
    tx = transactions.add.call_args[0][0]
    assert tx.amount == 30.0 and tx.user_id == 7 and tx.cart_items[0]["product_id"] == 1


def test_create_refuses_unconfigured_paypal_without_simulation():
    svc, *_ = _service(allow_simulation=False)
    with pytest.raises(PayPalCheckoutError, match="not configured"):
        svc.create_order(CreatePayPalOrderRequest(), 7, "/r", "/c")


def test_create_requires_an_owner():
    svc, _, transactions, _ = _service()
    with pytest.raises(AuthenticationFailedError):
        svc.create_order(CreatePayPalOrderRequest(), None, "/r", "/c")
    transactions.add.assert_not_called()


def test_capture_requires_user_and_own_session():
    svc, *_ = _service(tx=_tx(user_id=2))
    with pytest.raises(AuthenticationFailedError):
        svc.capture_order(CapturePayPalOrderRequest(paypal_order_id="PP1"), None)
    with pytest.raises(PayPalSessionForbiddenError):
        svc.capture_order(CapturePayPalOrderRequest(paypal_order_id="PP1"), SimpleNamespace(id=1))


def test_capture_never_claims_an_ownerless_session():
    tx = _tx(user_id=None)
    svc, client, *_ = _service(configured=True, tx=tx)
    with pytest.raises(PayPalSessionForbiddenError):
        svc.capture_order(CapturePayPalOrderRequest(paypal_order_id="PP1"), SimpleNamespace(id=1))
    assert tx.user_id is None
    client.capture_order.assert_not_called()


def test_capture_rejects_amount_mismatch():
    svc, client, *_ = _service(configured=True, tx=_tx(user_id=1))
    client.capture_order.return_value = {"status": "COMPLETED", "purchase_units": [{"payments": {"captures": [
        {"status": "COMPLETED", "id": "CAP", "amount": {"value": "1.00", "currency_code": "EUR"}}]}}]}
    with pytest.raises(PayPalCheckoutError, match="Amount reconciliation"):
        svc.capture_order(CapturePayPalOrderRequest(paypal_order_id="PP1"), SimpleNamespace(id=1))


def test_capture_places_order_from_snapshot_and_completes_session():
    tx = _tx(user_id=1)
    svc, client, transactions, orders = _service(configured=True, tx=tx)
    client.capture_order.return_value = {"status": "COMPLETED", "purchase_units": [{"payments": {"captures": [
        {"status": "COMPLETED", "id": "CAP", "amount": {"value": "30.00", "currency_code": "EUR"}}]}}]}
    request = CapturePayPalOrderRequest(paypal_order_id="PP1", items=[{"product_id": 666, "quantity": 50}])
    result = svc.capture_order(request, SimpleNamespace(id=1))
    payload = orders.create_order.call_args.kwargs["payload"]
    assert [i.product_id for i in payload.items] == [1]  # client items ignored
    orders.update_status.assert_called_once()
    assert (tx.status, tx.capture_id, tx.order_id) == ("COMPLETED", "CAP", 9)
    assert result["transaction_id"] == "CAP"
    assert transactions.commit.call_count == 2  # capture recorded first, then the order linked


# ---- PayPalWebhookHandler -----------------------------------------------------

def _paypal_order(value="30.00", status="COMPLETED"):
    """The PayPal order as the API returns it now (the webhook reads it again before settling)."""
    return {"id": "PP1", "status": "COMPLETED", "purchase_units": [{"payments": {"captures": [
        {"status": status, "id": "CAP", "amount": {"value": value, "currency_code": "EUR"}}]}}]}


def _webhook(tx, user=SimpleNamespace(id=1), current=None):
    client = MagicMock(webhook_id="WH", environment="sandbox")
    client.verify_webhook_signature.return_value = True
    client.get_order_details.return_value = current or _paypal_order()
    transactions = MagicMock()
    transactions.get_by_paypal_order_id.return_value = tx
    transactions.get_by_capture_id.return_value = None
    transactions.lock.side_effect = lambda t: t
    orders = MagicMock()
    orders.create_order.return_value = SimpleNamespace(id=9, order_number="ORD-1", total_amount=30.0)
    finalizer = PayPalOrderFinalizer(transactions, orders, order_lookup=lambda _id: None,
                                     order_by_payment_reference=lambda _ref: None, environment="sandbox")
    return PayPalWebhookHandler(client, transactions, finalizer, user_loader=lambda _uid: user), orders


def _capture_event(value="30.00", status="COMPLETED"):
    return {"event_type": "PAYMENT.CAPTURE.COMPLETED", "resource": {
        "id": "CAP", "status": status, "amount": {"value": value, "currency_code": "EUR"},
        "supplementary_data": {"related_ids": {"order_id": "PP1"}}}}


def test_webhook_creates_the_order_after_valid_signature():
    tx = _tx(user_id=1)
    handler, orders = _webhook(tx)
    event = _capture_event()
    assert handler.handle(event, {"paypal-transmission-sig": "sig"})["event_type"] == "PAYMENT.CAPTURE.COMPLETED"
    assert (tx.status, tx.capture_id, tx.order_id) == ("COMPLETED", "CAP", 9)
    orders.create_order.assert_called_once()
    with pytest.raises(PayPalCheckoutError, match="Missing"):
        handler.handle(event, {})


def test_webhook_is_idempotent_and_never_completes_without_an_order():
    tx = _tx(user_id=1, order_id=9, status="COMPLETED", capture_id="CAP")
    handler, orders = _webhook(tx)
    handler.handle(_capture_event(), {"paypal-transmission-sig": "sig"})
    orders.create_order.assert_not_called()

    mismatched = _tx(user_id=1)
    handler, orders = _webhook(mismatched, current=_paypal_order(value="1.00"))
    handler.handle(_capture_event(value="1.00"), {"paypal-transmission-sig": "sig"})
    assert (mismatched.status, mismatched.order_id) == ("CREATED", None)
    orders.create_order.assert_not_called()


def test_capture_after_webhook_does_not_charge_twice():
    """Webhook first, browser second: the browser gets the webhook's order, PayPal is not called."""
    tx = _tx(user_id=1)
    handler, _ = _webhook(tx)
    handler.handle(_capture_event(), {"paypal-transmission-sig": "sig"})

    svc, client, _, _ = _service(configured=True, tx=tx)
    svc._finalizer._order_lookup = lambda oid: SimpleNamespace(id=oid, order_number="ORD-1", payment_method="PayPal")
    result = svc.capture_order(CapturePayPalOrderRequest(paypal_order_id="PP1"), SimpleNamespace(id=1))
    client.capture_order.assert_not_called()
    assert (result["order_id"], result["transaction_id"], result.get("idempotent")) == (9, "CAP", True)


def test_capture_recovers_when_paypal_reports_already_captured():
    from app.plugins.paypal.service import PayPalAPIError

    tx = _tx(user_id=1)
    svc, client, _, orders = _service(configured=True, tx=tx)
    client.capture_order.side_effect = PayPalAPIError(
        "dup", status_code=422, details={"details": [{"issue": "ORDER_ALREADY_CAPTURED"}]})
    client.get_order_details.return_value = {"status": "COMPLETED", "purchase_units": [{"payments": {"captures": [
        {"status": "COMPLETED", "id": "CAP", "amount": {"value": "30.00", "currency_code": "EUR"}}]}}]}
    result = svc.capture_order(CapturePayPalOrderRequest(paypal_order_id="PP1"), SimpleNamespace(id=1))
    assert result["order_id"] == 9 and tx.capture_id == "CAP"
    orders.create_order.assert_called_once()


def test_order_created_before_a_crash_is_reused():
    tx = _tx(user_id=1, status="CAPTURED", capture_id="CAP")
    svc, client, _, orders = _service(configured=True, tx=tx)
    svc._finalizer._order_by_payment_reference = lambda ref: SimpleNamespace(id=5, order_number="ORD-5", payment_method="PayPal") if ref == "CAP" else None
    result = svc.capture_order(CapturePayPalOrderRequest(paypal_order_id="PP1"), SimpleNamespace(id=1))
    assert (result["order_id"], tx.order_id, tx.status) == (5, 5, "COMPLETED")
    client.capture_order.assert_not_called()
    orders.create_order.assert_not_called()


# ---- 2026-11-30 assessment (PayPal aligned with Stripe) ------------------------------

def test_m01_long_customer_notes_are_truncated_to_the_order_limit():
    """1990 characters of notes plus the capture prefix still fit CreateOrderPayload (max 2000)."""
    tx = _tx(user_id=1, customer_notes="x" * 2000)
    svc, client, _, orders = _service(configured=True, tx=tx)
    client.capture_order.return_value = _paypal_order()
    svc.capture_order(CapturePayPalOrderRequest(paypal_order_id="PP1"), SimpleNamespace(id=1))
    notes = orders.create_order.call_args.kwargs["payload"].customer_notes
    assert len(notes) == 2000 and notes.startswith("[PayPal TxID: CAP")


def test_m01_m02_order_failure_after_capture_refunds_automatically():
    tx = _tx(user_id=1)
    svc, client, transactions, orders = _service(configured=True, tx=tx)
    refunds = []
    svc._finalizer._refund_capture = refunds.append
    client.capture_order.return_value = _paypal_order()
    orders.create_order.side_effect = DomainValidationError("Out of stock.")
    with pytest.raises(PayPalCheckoutError, match="automatically refunded"):
        svc.capture_order(CapturePayPalOrderRequest(paypal_order_id="PP1"), SimpleNamespace(id=1))
    assert refunds == ["CAP"] and tx.status == "REFUNDED"


def test_m02_refund_pending_session_never_gets_an_order():
    """A failed refund leaves REFUND_PENDING: neither a new capture nor a webhook may turn it into an order."""
    tx = _tx(user_id=1, status="REFUND_PENDING", capture_id="CAP")
    svc, client, _, orders = _service(configured=True, tx=tx)
    with pytest.raises(PayPalCheckoutError, match="refunded or disputed"):
        svc.capture_order(CapturePayPalOrderRequest(paypal_order_id="PP1"), SimpleNamespace(id=1))
    handler, webhook_orders = _webhook(tx)
    handler.handle(_capture_event(), {"paypal-transmission-sig": "sig"})
    assert tx.status == "REFUND_PENDING"
    orders.create_order.assert_not_called()
    webhook_orders.create_order.assert_not_called()


def test_m02_order_committed_despite_an_error_is_kept_not_refunded():
    tx = _tx(user_id=1)
    svc, client, _, orders = _service(configured=True, tx=tx)
    refunds = []
    svc._finalizer._refund_capture = refunds.append
    committed = SimpleNamespace(id=9, order_number="ORD-9", total_amount=30.0, user_id=1, payment_method="PayPal")
    calls = {"n": 0}

    def by_reference(ref):
        calls["n"] += 1
        return committed if calls["n"] > 1 else None
    svc._finalizer._order_by_payment_reference = by_reference
    client.capture_order.return_value = _paypal_order()
    orders.create_order.side_effect = RuntimeError("publish failed after commit")
    result = svc.capture_order(CapturePayPalOrderRequest(paypal_order_id="PP1"), SimpleNamespace(id=1))
    assert result["order_id"] == 9 and refunds == []


def test_m03_webhook_settles_from_paypal_current_state_not_the_event():
    """A completion event replayed after a refund: PayPal now reports the capture REFUNDED, no order."""
    tx = _tx(user_id=1)
    handler, orders = _webhook(tx, current=_paypal_order(status="REFUNDED"))
    handler.handle(_capture_event(), {"paypal-transmission-sig": "sig"})
    orders.create_order.assert_not_called()
    assert tx.order_id is None


def test_m03_webhook_asks_paypal_to_retry_when_unreachable():
    from app.plugins.paypal.service import PayPalAPIError

    tx = _tx(user_id=1)
    handler, orders = _webhook(tx)
    handler._client.get_order_details.side_effect = PayPalAPIError("down", status_code=503)
    assert handler.handle(_capture_event(), {"paypal-transmission-sig": "sig"})["status"] == "retry"
    orders.create_order.assert_not_called()


def _refund_event():
    return {"event_type": "PAYMENT.CAPTURE.REFUNDED", "resource": {"id": "REF1", "status": "COMPLETED", "links": [
        {"rel": "up", "href": "https://api-m.paypal.com/v2/payments/captures/CAP"}]}}


def test_m03_full_refund_cancels_an_unshipped_order():
    tx = _tx(user_id=1, status="COMPLETED", capture_id="CAP", order_id=9)
    handler, orders = _webhook(tx)
    handler._transactions.get_by_capture_id.return_value = tx
    handler._finalizer._order_lookup = lambda _id: SimpleNamespace(id=9, order_number="ORD-9", status="processing")
    handler._client.get_capture.return_value = {"id": "CAP", "status": "REFUNDED"}
    handler.handle(_refund_event(), {"paypal-transmission-sig": "sig"})
    orders.update_status.assert_called_once_with(order_id=9, new_status="cancelled")
    assert tx.status == "REFUNDED"


def test_m03_refund_event_is_checked_against_paypal():
    """A refund event PayPal does not confirm (capture still COMPLETED) changes nothing."""
    tx = _tx(user_id=1, status="COMPLETED", capture_id="CAP", order_id=9)
    handler, orders = _webhook(tx)
    handler._transactions.get_by_capture_id.return_value = tx
    handler._client.get_capture.return_value = {"id": "CAP", "status": "COMPLETED"}
    handler.handle(_refund_event(), {"paypal-transmission-sig": "sig"})
    orders.update_status.assert_not_called()
    assert tx.status == "COMPLETED"


def _dispute_event():
    return {"event_type": "CUSTOMER.DISPUTE.CREATED", "resource": {
        "dispute_id": "PP-D-1", "disputed_transactions": [{"seller_transaction_id": "CAP"}]}}


def test_r3_06_a_dispute_already_resolved_holds_nothing():
    """A CUSTOMER.DISPUTE.CREATED replayed after the dispute was closed: PayPal says RESOLVED, the order stays."""
    tx = _tx(user_id=1, status="COMPLETED", capture_id="CAP", order_id=9)
    handler, orders = _webhook(tx)
    handler._transactions.get_by_capture_id.return_value = tx
    handler._client.get_dispute.return_value = {"dispute_id": "PP-D-1", "status": "RESOLVED",
                                                "disputed_transactions": [{"seller_transaction_id": "CAP"}]}
    handler._finalizer._order_lookup = lambda _id: SimpleNamespace(id=9, order_number="ORD-9", status="processing")
    handler.handle(_dispute_event(), {"paypal-transmission-sig": "sig"})
    orders.update_status.assert_not_called()
    assert tx.status == "COMPLETED"


def test_r3_06_dispute_lookup_failure_asks_paypal_to_retry():
    from app.plugins.paypal.service import PayPalAPIError

    tx = _tx(user_id=1, status="CAPTURED", capture_id="CAP")
    handler, _orders = _webhook(tx)
    handler._transactions.get_by_capture_id.return_value = tx
    handler._client.get_dispute.side_effect = PayPalAPIError("down", status_code=503)
    assert handler.handle(_dispute_event(), {"paypal-transmission-sig": "sig"})["status"] == "retry"
    assert tx.status == "CAPTURED"


def test_m03_dispute_before_the_order_blocks_it_for_good():
    tx = _tx(user_id=1, status="CAPTURED", capture_id="CAP")
    handler, orders = _webhook(tx)
    handler._transactions.get_by_capture_id.return_value = tx
    handler._client.get_dispute.return_value = {"dispute_id": "PP-D-1", "status": "OPEN",
                                                "disputed_transactions": [{"seller_transaction_id": "CAP"}]}
    handler.handle(_dispute_event(), {"paypal-transmission-sig": "sig"})
    handler._client.get_dispute.assert_called_once_with("PP-D-1")
    assert tx.status == "DISPUTED"
    svc, *_ = _service(configured=True, tx=tx)
    with pytest.raises(PayPalCheckoutError, match="refunded or disputed"):
        svc.capture_order(CapturePayPalOrderRequest(paypal_order_id="PP1"), SimpleNamespace(id=1))


def test_l03_capture_request_never_fills_the_snapshot():
    """Delivery and tax fields missing from the snapshot are not taken from the capture request."""
    tx = _tx(user_id=1, shipping_info={"shipping_address": "Via Roma 1"})
    svc, client, _, orders = _service(configured=True, tx=tx)
    client.capture_order.return_value = _paypal_order()
    request = CapturePayPalOrderRequest(paypal_order_id="PP1", shipping_country="US", billing_country="US",
                                        customer_notes="injected", is_pay_in_3=True)
    svc.capture_order(request, SimpleNamespace(id=1))
    payload = orders.create_order.call_args.kwargs["payload"]
    assert payload.shipping_country is None and payload.billing_country is None
    assert "injected" not in (payload.customer_notes or "") and payload.payment_method == "PayPal"


def test_l05_reference_owned_by_another_customer_is_not_reused():
    tx = _tx(user_id=1, status="CAPTURED", capture_id="CAP")
    svc, *_ = _service(configured=True, tx=tx)
    svc._finalizer._order_by_payment_reference = lambda ref: SimpleNamespace(id=5, user_id=2, order_number="ORD-5")
    with pytest.raises(PayPalCheckoutError, match="recording the order"):
        svc.capture_order(CapturePayPalOrderRequest(paypal_order_id="PP1"), SimpleNamespace(id=1))
    assert tx.order_id is None


def test_l05_a_session_never_switches_to_another_capture():
    tx = _tx(user_id=1, status="CAPTURED", capture_id="CAP")
    svc, *_ = _service(configured=True, tx=tx)
    with pytest.raises(PayPalCheckoutError, match="Invalid response"):
        svc._finalizer.record_capture(tx, "OTHER")
    assert tx.capture_id == "CAP"


def test_m04_simulated_capture_is_refused_when_simulation_is_off():
    tx = _tx(user_id=1, paypal_order_id="sim_order_1", status="CAPTURED", capture_id="sim_tx_sim_order_1")
    svc, *_ = _service(configured=False, allow_simulation=False, tx=tx)
    with pytest.raises(PayPalCheckoutError, match="Simulated payments"):
        svc._finalizer.finalize_captured_transaction(tx, SimpleNamespace(id=1))


def test_m04_debug_alone_does_not_allow_simulation():
    from app.plugins.paypal.env import simulation_allowed

    assert simulation_allowed(SimpleNamespace(DEBUG=True, ENVIRONMENT="staging")) is False
    assert simulation_allowed(SimpleNamespace(DEBUG=True, ENVIRONMENT="development")) is False
    assert simulation_allowed(SimpleNamespace(ENVIRONMENT="development", ALLOW_PAYMENT_SIMULATION=True)) is True
    assert simulation_allowed(SimpleNamespace(ENVIRONMENT="production", ALLOW_PAYMENT_SIMULATION=True)) is False
    assert simulation_allowed(SimpleNamespace(payment_simulation_allowed=False, ENVIRONMENT="test", ALLOW_PAYMENT_SIMULATION=True)) is False
