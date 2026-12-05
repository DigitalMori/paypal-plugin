"""PayPal refunds through ZenShop returns (core contract ``OrderRefundGateway``)."""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

from app.plugins.paypal.refunds import PayPalRefundGateway, charged_amount
from app.plugins.paypal.service import PayPalAPIError

CAPTURE = "CAP123"


def _tx(**overrides):
    values = dict(id=1, capture_id=CAPTURE, order_id=7, status="COMPLETED", amount=110.0, currency="USD",
                  base_amount=100.0, base_currency="EUR", exchange_rate=1.1)
    values.update(overrides)
    return SimpleNamespace(**values)


class _Transactions:
    def __init__(self, tx):
        self.tx = tx

    def get_by_capture_id(self, capture_id):
        return self.tx if self.tx and self.tx.capture_id == capture_id else None

    def get_by_order_id(self, order_id):
        return self.tx if self.tx and self.tx.order_id == order_id else None


def _gateway(tx, client=None):
    client = client or MagicMock()
    client.refund_capture.return_value = {"id": "REF1"}
    return PayPalRefundGateway(client, _Transactions(tx)), client


def test_a_partial_refund_is_converted_to_the_capture_currency_with_the_return_as_request_id():
    gateway, client = _gateway(_tx())
    result = gateway.refund(CAPTURE, 20.0, idempotency_key="zenshop-return-5")
    assert result.success and result.transaction_id == "REF1"
    client.refund_capture.assert_called_once_with(CAPTURE, 22.0, "USD", request_id="zenshop-return-5")


def test_the_whole_payment_is_exact_and_no_amount_refunds_what_is_left():
    assert charged_amount(_tx(exchange_rate=1.0999999), Decimal("100")) == Decimal("110.0")
    gateway, client = _gateway(_tx())
    assert gateway.refund(CAPTURE, None).success
    assert client.refund_capture.call_args.args[1] is None


def test_sessions_without_a_base_amount_were_already_in_the_store_currency():
    assert charged_amount(_tx(base_amount=None, exchange_rate=None, amount=50.0), Decimal("20")) == Decimal("20")
    assert charged_amount(_tx(base_amount=None, exchange_rate=None, amount=50.0), Decimal("50")) == Decimal("50.0")


def test_paypal_errors_become_a_failed_result():
    client = MagicMock()
    gateway, _ = _gateway(_tx(), client)
    client.refund_capture.side_effect = PayPalAPIError("PayPal refund failed")
    result = gateway.refund(CAPTURE, 20.0)
    assert not result.success and "refund failed" in result.error_message


def test_only_a_completed_capture_of_the_order_is_found_and_simulations_move_no_money():
    assert _gateway(_tx())[0].transaction_for_order(7) == CAPTURE
    assert _gateway(_tx())[0].transaction_for_order(8) is None
    assert _gateway(_tx(status="CAPTURED"))[0].transaction_for_order(7) is None
    assert not _gateway(None)[0].refund(CAPTURE, 1.0).success
    gateway, client = _gateway(_tx(capture_id="sim_tx_x"))
    assert gateway.refund("sim_tx_x", 1.0).success
    client.refund_capture.assert_not_called()
