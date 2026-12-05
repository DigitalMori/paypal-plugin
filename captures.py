"""Capture of authorized PayPal payments when the order ships, release when it is cancelled.

Core contract ``CapturableGateway``: with "capture on shipment" the order is created with intent AUTHORIZE and the
money is only held (``tx.capture_id`` then holds the *authorization* id; it becomes the capture id once taken).
Both calls are idempotent (``PayPal-Request-Id``): when PayPal refuses, the authorization and the order are read
again, so a capture that already happened or an authorization that lapsed is told apart from a real failure.
"""

import logging
from typing import Any, Optional

from app.core.payment import CapturableGateway, PaymentResult
from app.plugins.paypal.finalizer import SIMULATED_CAPTURE_PREFIX, STATUS_AUTHORIZED, STATUS_COMPLETED, STATUS_VOIDED
from app.plugins.paypal.reconciliation import capture_from_order
from app.plugins.paypal.repository import PayPalTransactionRepository
from app.plugins.paypal.service import PayPalAPIError, PayPalClient

logger = logging.getLogger(__name__)

CAPTURE_ON_SHIPMENT_KEY = "paypal_capture_on_shipment"
_UNKNOWN = "This PayPal payment is not waiting for a capture."
_UNAVAILABLE = "PayPal could not be reached to confirm the payment. Try again."
_LAPSED = "The authorization expired or was released: the customer has to pay again."
_LAPSED_STATUSES = frozenset({"EXPIRED", "VOIDED", "DENIED"})


def capture_on_shipment_enabled(extra_settings: Any) -> bool:
    """True when the store only authorizes at checkout and captures when the order ships."""
    value = (extra_settings or {}).get(CAPTURE_ON_SHIPMENT_KEY)
    return value is True or str(value).strip().lower() in ("1", "true", "on", "yes")


class PayPalCaptureGateway(CapturableGateway):
    def __init__(self, client: PayPalClient, transactions: PayPalTransactionRepository):
        self._client = client
        self._transactions = transactions

    def pending_capture_for_order(self, order_id: int) -> Optional[str]:
        tx = self._transactions.get_by_order_id(order_id)
        return tx.capture_id if tx is not None and tx.status == STATUS_AUTHORIZED and tx.capture_id else None

    def capture(self, transaction_id: str, idempotency_key: Optional[str] = None) -> PaymentResult:
        tx = self._held(transaction_id)
        if tx is None:
            return PaymentResult(success=False, error_message=_UNKNOWN)
        if transaction_id.startswith(SIMULATED_CAPTURE_PREFIX):
            return self._settled(tx, STATUS_COMPLETED, transaction_id)
        try:
            capture = self._client.capture_authorization(transaction_id, request_id=idempotency_key)
        except PayPalAPIError as exc:
            return self._after_failed_capture(tx, transaction_id, exc)
        if capture.get("status") != "COMPLETED":  # PENDING: PayPal holds the money back (review, e-check)
            return PaymentResult(success=False, error_message=f"PayPal has not completed the capture ({capture.get('status')}). Try again later.")
        return self._settled(tx, STATUS_COMPLETED, str(capture.get("id") or transaction_id))

    def void(self, transaction_id: str, idempotency_key: Optional[str] = None) -> PaymentResult:
        tx = self._held(transaction_id)
        if tx is None:
            return PaymentResult(success=False, error_message=_UNKNOWN)
        if transaction_id.startswith(SIMULATED_CAPTURE_PREFIX):
            return self._settled(tx, STATUS_VOIDED, transaction_id)
        try:
            self._client.void_authorization(transaction_id, request_id=idempotency_key)
        except PayPalAPIError as exc:
            status = self._authorization_status(transaction_id)
            if status in _LAPSED_STATUSES:
                return self._settled(tx, STATUS_VOIDED, transaction_id)  # released already, or it lapsed
            logger.error("PayPal release of %s failed: %s", transaction_id, exc)
            return PaymentResult(success=False, error_message=_UNAVAILABLE if status is None else str(exc))
        return self._settled(tx, STATUS_VOIDED, transaction_id)

    # ---- internals ---------------------------------------------------------------------------

    def _after_failed_capture(self, tx: Any, authorization_id: str, exc: PayPalAPIError) -> PaymentResult:
        status = self._authorization_status(authorization_id)
        if status in ("CAPTURED", "PARTIALLY_CAPTURED"):
            captured = self._captured_id(tx)
            if captured:
                return self._settled(tx, STATUS_COMPLETED, captured)  # already captured: nothing left to do
        logger.error("PayPal capture of %s failed: %s", authorization_id, exc)
        if status is None:
            return PaymentResult(success=False, error_message=_UNAVAILABLE)
        if status in _LAPSED_STATUSES:
            return PaymentResult(success=False, error_message=_LAPSED)
        return PaymentResult(success=False, error_message=str(exc))

    def _held(self, authorization_id: str) -> Optional[Any]:
        tx = self._transactions.get_by_capture_id(authorization_id)
        return tx if tx is not None and tx.status == STATUS_AUTHORIZED else None

    def _authorization_status(self, authorization_id: str) -> Optional[str]:
        try:
            return str(self._client.get_authorization(authorization_id).get("status") or "").upper() or "UNKNOWN"
        except PayPalAPIError:
            return None

    def _captured_id(self, tx: Any) -> Optional[str]:
        try:
            capture = capture_from_order(self._client.get_order_details(tx.paypal_order_id))
        except PayPalAPIError:
            return None
        return str(capture["id"]) if capture and capture.get("status") == "COMPLETED" and capture.get("id") else None

    def _settled(self, tx: Any, status: str, capture_id: str) -> PaymentResult:
        tx = self._transactions.lock(tx)
        tx.status = status
        if status == STATUS_COMPLETED:
            tx.capture_id = capture_id  # from now on the capture id: refunds and webhooks look it up
        self._transactions.commit()
        return PaymentResult(success=True, transaction_id=capture_id)
