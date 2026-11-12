"""Verification and handling of signed PayPal webhook notifications.

A completion webhook settles the session exactly like the browser capture does: the capture is
reconciled against the snapshot, recorded, and the order is created through the shared
``PayPalOrderFinalizer``. A session is never marked COMPLETED without its order, so a webhook that
arrives before (or instead of) the browser capture cannot leave a paid customer without an order.
"""

import logging
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

from app.plugins.paypal.errors import PayPalCheckoutError, PayPalConfigurationError
from app.plugins.paypal.finalizer import PayPalOrderFinalizer
from app.plugins.paypal.models import PayPalTransactionORM
from app.plugins.paypal.reconciliation import capture_from_order, verify_capture
from app.plugins.paypal.repository import PayPalTransactionRepository
from app.plugins.paypal.service import PayPalClient
from app.schemas.user import UserInternal

logger = logging.getLogger(__name__)

CAPTURE_COMPLETED = "PAYMENT.CAPTURE.COMPLETED"
ORDER_COMPLETED = "CHECKOUT.ORDER.COMPLETED"
COMPLETION_EVENTS = (CAPTURE_COMPLETED, ORDER_COMPLETED)
TEST_WEBHOOK_ID = "zenshop_paypal_webhook"


def _header(headers: Mapping[str, str], name: str) -> str:
    return headers.get(name) or headers.get(name.lower()) or ""


class PayPalWebhookHandler:
    def __init__(
        self,
        client: PayPalClient,
        transactions: PayPalTransactionRepository,
        finalizer: PayPalOrderFinalizer,
        user_loader: Callable[[int], Optional[UserInternal]],
        default_webhook_id: str = "",
    ):
        self._client = client
        self._transactions = transactions
        self._finalizer = finalizer
        self._user_loader = user_loader
        self._default_webhook_id = default_webhook_id

    def _webhook_id(self) -> str:
        webhook_id = (self._client.webhook_id or self._default_webhook_id or "").strip()
        if webhook_id:
            return webhook_id
        if self._client._is_test_env():
            return TEST_WEBHOOK_ID
        logger.error("PayPal Webhook ID not configured. Unable to verify the webhook signature.")
        raise PayPalConfigurationError("PayPal Webhook ID is not configured in the backoffice.")

    def handle(self, event: Dict[str, Any], headers: Mapping[str, str]) -> Dict[str, Any]:
        """Verify the signature, then idempotently settle the matching session."""
        webhook_id = self._webhook_id()
        signature = _header(headers, "PAYPAL-TRANSMISSION-SIG")
        if not signature:
            raise PayPalCheckoutError("Missing PayPal webhook cryptographic signature.")

        if not self._client.verify_webhook_signature(
            transmission_id=_header(headers, "PAYPAL-TRANSMISSION-ID"),
            transmission_time=_header(headers, "PAYPAL-TRANSMISSION-TIME"),
            cert_url=_header(headers, "PAYPAL-CERT-URL"),
            auth_algo=_header(headers, "PAYPAL-AUTH-ALGO"),
            transmission_sig=signature,
            webhook_id=webhook_id,
            webhook_event=event,
        ):
            raise PayPalCheckoutError("Invalid PayPal webhook signature.")

        event_type = event.get("event_type", "")
        if event_type in COMPLETION_EVENTS:
            self._settle(event_type, event.get("resource") or {})
        return {"status": "success", "event_type": event_type}

    # ---- settlement ----------------------------------------------------------------

    @staticmethod
    def _capture_and_order_ref(event_type: str, resource: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        if event_type == CAPTURE_COMPLETED:
            related = (resource.get("supplementary_data") or {}).get("related_ids") or {}
            return resource, related.get("order_id")
        return capture_from_order(resource), resource.get("id")

    def _session_for(self, capture: Optional[Dict[str, Any]], order_ref: Optional[str]) -> Optional[PayPalTransactionORM]:
        tx = self._transactions.get_by_paypal_order_id(order_ref) if order_ref else None
        if tx is None and capture and capture.get("id"):
            tx = self._transactions.get_by_capture_id(capture["id"])
        return tx

    def _settle(self, event_type: str, resource: Dict[str, Any]) -> None:
        capture, order_ref = self._capture_and_order_ref(event_type, resource)
        tx = self._session_for(capture, order_ref)
        if tx is None:
            logger.warning("PayPal webhook %s does not match any checkout session (order %s).", event_type, order_ref)
            return
        if tx.order_id:
            return  # already settled (idempotent)

        try:
            capture_id = verify_capture(capture, tx)
        except PayPalCheckoutError:
            logger.error("PayPal webhook %s rejected for session %s: capture does not match the snapshot.", event_type, tx.paypal_order_id)
            return
        tx = self._finalizer.record_capture(tx, capture_id)

        user = self._user_loader(tx.user_id) if tx.user_id else None
        if user is None:
            logger.error("PayPal session %s captured but its owner cannot be resolved; order left for manual review.", tx.paypal_order_id)
            return
        try:
            self._finalizer.finalize_captured_transaction(tx, user)
        except PayPalCheckoutError:
            # The capture is recorded: the browser capture (or a webhook retry) finalizes without charging again.
            logger.error("PayPal session %s captured but the order could not be created yet.", tx.paypal_order_id)
