"""PayPal authorize-then-capture: authorize at checkout, capture when the order ships, release when it is cancelled."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from app.plugins.paypal.captures import PayPalCaptureGateway, capture_on_shipment_enabled
from app.plugins.paypal.checkout import PayPalCheckoutService
from app.plugins.paypal.errors import PayPalCheckoutError
from app.plugins.paypal.finalizer import AUTHORIZE_KEY, PayPalOrderFinalizer
from app.plugins.paypal.reconciliation import authorization_from_order, verify_authorization
from app.plugins.paypal.service import PayPalAPIError, PayPalClient

AUTH = "AUTH123"


def _tx(**overrides):
    values = dict(id=1, paypal_order_id="ORD1", user_id=7, capture_id=AUTH, order_id=5, status="AUTHORIZED", amount=10.0,
                  currency="EUR", shipping_info={AUTHORIZE_KEY: True}, cart_items=[], discount_codes=[], is_pay_in_3=False)
    values.update(overrides)
    return SimpleNamespace(**values)


def _authorized_order(status="CREATED", value="10.00", currency="EUR"):
    return {"status": "COMPLETED", "purchase_units": [{"payments": {"authorizations": [
        {"id": AUTH, "status": status, "amount": {"value": value, "currency_code": currency}}]}}]}


# ---- reconciliation ------------------------------------------------------------------------------------------

def test_an_authorization_matching_the_snapshot_is_accepted():
    assert verify_authorization(authorization_from_order(_authorized_order()), _tx()) == AUTH


@pytest.mark.parametrize("order", [
    _authorized_order(status="PENDING"), _authorized_order(value="9.99"), _authorized_order(currency="USD"), {"purchase_units": []},
])
def test_an_authorization_that_does_not_settle_the_snapshot_is_refused(order):
    with pytest.raises(PayPalCheckoutError):
        verify_authorization(authorization_from_order(order), _tx())


# ---- client ------------------------------------------------------------------------------------------------------

def _client(handler):
    client = PayPalClient("id", "secret", "sandbox")
    client.get_access_token = lambda: "token"
    real = httpx.Client
    httpx.Client = lambda **kw: real(transport=httpx.MockTransport(handler), **{k: v for k, v in kw.items() if k != "transport"})
    return client, real


def test_create_order_asks_for_intent_authorize_only_when_told_to():
    seen = []
    client, real = _client(lambda r: (seen.append(json.loads(r.content)) or httpx.Response(201, json={"id": "O", "links": []})))
    try:
        client.create_order(10, "EUR", authorize_only=True)
        client.create_order(10, "EUR")
    finally:
        httpx.Client = real
    assert [s["intent"] for s in seen] == ["AUTHORIZE", "CAPTURE"]


def test_capture_and_void_use_the_authorization_endpoints_with_a_request_id():
    seen = []
    client, real = _client(lambda r: (seen.append((r.url.path, dict(r.headers).get("paypal-request-id"), r.content)) or httpx.Response(201, json={"id": "C1", "status": "COMPLETED"})))
    try:
        client.capture_authorization(AUTH, request_id="zenshop-capture-order-5")
        client.void_authorization(AUTH, request_id="zenshop-void-order-5")
    finally:
        httpx.Client = real
    assert seen[0][0] == f"/v2/payments/authorizations/{AUTH}/capture" and seen[0][1] == "zenshop-capture-order-5"
    assert json.loads(seen[0][2]) == {"final_capture": True}
    assert seen[1][0] == f"/v2/payments/authorizations/{AUTH}/void" and seen[1][1] == "zenshop-void-order-5"


# ---- checkout ----------------------------------------------------------------------------------------------------

def _service(capture_on_shipment, authorize_response=None):
    client = MagicMock(is_configured=True, environment="sandbox")
    client.create_order.return_value = {"id": "ORD1", "status": "CREATED", "links": []}
    client.authorize_order.return_value = authorize_response or _authorized_order()
    transactions, finalizer = MagicMock(), MagicMock()
    service = PayPalCheckoutService(client, transactions, MagicMock(), finalizer, "EUR", False,
                                    capture_on_shipment=capture_on_shipment)
    return service, client, transactions, finalizer


def _start(service, pay_in_3=False):
    request = SimpleNamespace(is_pay_in_3=pay_in_3, reference_id="R", locale=None, currency=None)
    return service._start_provider_order(10.0, "EUR", request, "https://s/ok", "https://s/ko", authorize_only=service._capture_on_shipment and not pay_in_3)


def test_the_order_is_created_with_authorize_only_when_the_store_chose_it_and_never_for_pay_in_3():
    service, client, *_ = _service(True)
    _start(service)
    assert client.create_order.call_args.kwargs["authorize_only"] is True
    service, client, *_ = _service(True)
    _start(service, pay_in_3=True)
    assert "authorize_only" not in client.create_order.call_args.kwargs
    service, client, *_ = _service(False)
    _start(service)
    assert "authorize_only" not in client.create_order.call_args.kwargs


def test_authorize_reconciles_the_held_amount_and_reads_an_authorization_made_earlier():
    service, client, *_ = _service(True)
    assert service._authorize_and_reconcile(_tx(status="CREATED")) == AUTH
    client.authorize_order.side_effect = PayPalAPIError("x", 422, {"details": [{"issue": "ORDER_ALREADY_AUTHORIZED"}]})
    client.get_order_details.return_value = _authorized_order()
    assert service._authorize_and_reconcile(_tx(status="CREATED")) == AUTH
    client.get_order_details.return_value = _authorized_order(value="1.00")
    with pytest.raises(PayPalCheckoutError):
        service._authorize_and_reconcile(_tx(status="CREATED"))


# ---- finalizer ---------------------------------------------------------------------------------------------------

def _finalizer():
    transactions = MagicMock()
    transactions.lock.side_effect = lambda t: t
    finalizer = PayPalOrderFinalizer.__new__(PayPalOrderFinalizer)
    finalizer._transactions, finalizer._environment, finalizer._allow_simulation = transactions, "sandbox", False
    return finalizer


def test_a_held_payment_stays_authorized_after_its_order_is_created():
    finalizer, tx = _finalizer(), _tx(order_id=None, status="CREATED", capture_id=None)
    finalizer.record_capture(tx, AUTH, authorized=True)
    assert tx.status == "AUTHORIZED" and tx.capture_id == AUTH
    finalizer._complete(tx, 5)
    assert tx.status == "AUTHORIZED" and tx.order_id == 5


def test_a_payment_taken_at_once_still_completes():
    finalizer, tx = _finalizer(), _tx(order_id=None, status="CREATED", capture_id=None)
    finalizer.record_capture(tx, "CAP9")
    assert tx.status == "CAPTURED"
    finalizer._complete(tx, 5)
    assert tx.status == "COMPLETED"


# ---- gateway ------------------------------------------------------------------------------------------------------

class _Transactions:
    def __init__(self, tx):
        self.tx = tx

    def get_by_capture_id(self, capture_id):
        return self.tx if self.tx and self.tx.capture_id == capture_id else None

    def get_by_order_id(self, order_id):
        return self.tx if self.tx and self.tx.order_id == order_id else None

    def lock(self, tx):
        return tx

    def commit(self):
        pass


def _gateway(tx, client=None):
    return PayPalCaptureGateway(client or MagicMock(), _Transactions(tx))


def test_only_an_authorized_payment_of_the_order_is_pending():
    assert _gateway(_tx()).pending_capture_for_order(5) == AUTH
    assert _gateway(_tx()).pending_capture_for_order(6) is None
    assert _gateway(_tx(status="COMPLETED")).pending_capture_for_order(5) is None


def test_capture_takes_the_money_and_keeps_the_capture_id_for_refunds():
    tx, client = _tx(), MagicMock()
    client.capture_authorization.return_value = {"id": "CAP9", "status": "COMPLETED"}
    result = _gateway(tx, client).capture(AUTH, idempotency_key="zenshop-capture-order-5")
    assert result.success and result.transaction_id == "CAP9"
    client.capture_authorization.assert_called_once_with(AUTH, request_id="zenshop-capture-order-5")
    assert tx.status == "COMPLETED" and tx.capture_id == "CAP9"


def test_a_pending_capture_blocks_the_shipment_and_changes_nothing():
    tx, client = _tx(), MagicMock()
    client.capture_authorization.return_value = {"id": "CAP9", "status": "PENDING"}
    result = _gateway(tx, client).capture(AUTH)
    assert not result.success and "PENDING" in result.error_message and tx.status == "AUTHORIZED" and tx.capture_id == AUTH


def test_capturing_what_was_already_captured_is_a_success():
    tx, client = _tx(), MagicMock()
    client.capture_authorization.side_effect = PayPalAPIError("already", 422)
    client.get_authorization.return_value = {"status": "CAPTURED"}
    client.get_order_details.return_value = {"purchase_units": [{"payments": {"captures": [{"id": "CAP9", "status": "COMPLETED"}]}}]}
    assert _gateway(tx, client).capture(AUTH).success
    assert tx.status == "COMPLETED" and tx.capture_id == "CAP9"


def test_an_expired_authorization_or_an_unreachable_paypal_fails_the_capture_clearly():
    tx, client = _tx(), MagicMock()
    client.capture_authorization.side_effect = PayPalAPIError("denied", 422)
    client.get_authorization.return_value = {"status": "EXPIRED"}
    result = _gateway(tx, client).capture(AUTH)
    assert not result.success and "expired" in result.error_message and tx.status == "AUTHORIZED"
    client.get_authorization.side_effect = PayPalAPIError("down", 500)
    assert "Try again" in _gateway(tx, client).capture(AUTH).error_message


def test_void_releases_the_authorization_and_an_already_lapsed_one_counts_as_released():
    tx, client = _tx(), MagicMock()
    assert _gateway(tx, client).void(AUTH, idempotency_key="zenshop-void-order-5").success and tx.status == "VOIDED"
    client.void_authorization.assert_called_once_with(AUTH, request_id="zenshop-void-order-5")
    tx2, client2 = _tx(), MagicMock()
    client2.void_authorization.side_effect = PayPalAPIError("gone", 422)
    client2.get_authorization.return_value = {"status": "VOIDED"}
    assert _gateway(tx2, client2).void(AUTH).success and tx2.status == "VOIDED"
    client2.get_authorization.return_value = {"status": "CREATED"}
    assert not _gateway(_tx(), client2).void(AUTH).success


def test_a_payment_not_waiting_for_a_capture_is_refused_and_simulations_move_no_money():
    assert not _gateway(_tx(status="COMPLETED")).capture(AUTH).success
    assert not _gateway(None).void(AUTH).success
    sim, client = _tx(capture_id="sim_tx_x"), MagicMock()
    assert _gateway(sim, client).capture("sim_tx_x").success and sim.status == "COMPLETED"
    client.capture_authorization.assert_not_called()


def test_the_setting_reads_booleans_and_text():
    assert capture_on_shipment_enabled({"paypal_capture_on_shipment": True})
    assert capture_on_shipment_enabled({"paypal_capture_on_shipment": "true"})
    assert not capture_on_shipment_enabled({"paypal_capture_on_shipment": False}) and not capture_on_shipment_enabled(None)


# ---- webhook safety net ---------------------------------------------------------------------------------------

def test_the_order_completed_event_of_an_authorized_order_creates_the_order_as_authorized():
    from app.plugins.paypal.webhooks import ORDER_COMPLETED, PayPalWebhookHandler
    tx = _tx(order_id=None, status="CREATED", capture_id=None)
    handler = PayPalWebhookHandler.__new__(PayPalWebhookHandler)
    handler._transactions = MagicMock(get_by_paypal_order_id=MagicMock(return_value=tx), get_by_capture_id=MagicMock(return_value=None))
    handler._client = MagicMock(get_order_details=MagicMock(return_value=_authorized_order()))
    handler._finalizer = MagicMock()
    handler._finalizer.record_capture.side_effect = lambda t, cid, **kw: t
    handler._user_loader = lambda _id: SimpleNamespace(id=7)
    handler._settle(ORDER_COMPLETED, {"id": "ORD1"})
    assert handler._finalizer.record_capture.call_args.args[1] == AUTH
    assert handler._finalizer.record_capture.call_args.kwargs == {"authorized": True}
    handler._finalizer.finalize_captured_transaction.assert_called_once()
