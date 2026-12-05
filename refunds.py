"""Refunds of PayPal captures (core contract ``OrderRefundGateway``, used by order returns).

The refund amount arrives in the store currency; the capture is held in the currency the customer was charged
in, so it is converted with the rate frozen on the session. ``PayPal-Request-Id`` (the idempotency key of the
return) makes a retry of the same refund harmless.
"""

import logging
from decimal import Decimal
from typing import Any, Optional

from app.core.payment import OrderRefundGateway, PaymentResult
from app.plugins.paypal.finalizer import SIMULATED_CAPTURE_PREFIX
from app.plugins.paypal.repository import PayPalTransactionRepository
from app.plugins.paypal.service import PayPalAPIError, PayPalClient

logger = logging.getLogger(__name__)

_NOT_REFUNDABLE = "This PayPal payment can no longer be refunded."


def charged_amount(tx: Any, base_amount: Decimal) -> Decimal:
    """``base_amount`` (store currency) in the currency ``tx`` was charged in; the whole payment is exact.

    Sessions created before multi-currency have no base amount: ``amount`` was already in the store currency.
    """
    whole = Decimal(str(tx.base_amount if tx.base_amount is not None else tx.amount))
    if base_amount == whole:
        return Decimal(str(tx.amount))
    return base_amount * Decimal(str(tx.exchange_rate or 1))


class PayPalRefundGateway(OrderRefundGateway):
    def __init__(self, client: PayPalClient, transactions: PayPalTransactionRepository):
        self._client = client
        self._transactions = transactions

    def transaction_for_order(self, order_id: int) -> Optional[str]:
        tx = self._transactions.get_by_order_id(order_id)
        return tx.capture_id if tx is not None and tx.status == "COMPLETED" and tx.capture_id else None

    def refund(
        self, transaction_id: str, amount: Optional[float] = None, idempotency_key: Optional[str] = None,
    ) -> PaymentResult:
        tx = self._transactions.get_by_capture_id(transaction_id)
        if tx is None:
            return PaymentResult(success=False, error_message=_NOT_REFUNDABLE)
        if transaction_id.startswith(SIMULATED_CAPTURE_PREFIX):
            return PaymentResult(success=True, transaction_id=f"sim_re_{idempotency_key or transaction_id}")
        charged = None if amount is None else charged_amount(tx, Decimal(str(amount)))
        try:
            refund = self._client.refund_capture(
                transaction_id, float(charged) if charged is not None else None, tx.currency, request_id=idempotency_key,
            )
        except PayPalAPIError as exc:
            logger.error("PayPal refund of capture %s failed: %s", transaction_id, exc)
            return PaymentResult(success=False, error_message=str(exc))
        return PaymentResult(success=True, transaction_id=str(refund.get("id") or ""), raw_response=refund)
