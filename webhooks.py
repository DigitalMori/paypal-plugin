"""Verification and handling of signed PayPal webhook notifications."""

import logging
from typing import Any, Dict, Mapping

from app.plugins.paypal.errors import PayPalCheckoutError, PayPalConfigurationError
from app.plugins.paypal.repository import PayPalTransactionRepository
from app.plugins.paypal.service import PayPalClient

logger = logging.getLogger(__name__)

COMPLETION_EVENTS = ("PAYMENT.CAPTURE.COMPLETED", "CHECKOUT.ORDER.COMPLETED")
TEST_WEBHOOK_ID = "zenshop_paypal_webhook"


def _header(headers: Mapping[str, str], name: str) -> str:
    return headers.get(name) or headers.get(name.lower()) or ""


class PayPalWebhookHandler:
    def __init__(self, client: PayPalClient, transactions: PayPalTransactionRepository, default_webhook_id: str = ""):
        self._client = client
        self._transactions = transactions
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
        """Verify the signature, then idempotently mark the matching session as completed."""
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
            resource = event.get("resource", {})
            reference = resource.get("id") or resource.get("order_id")
            tx = self._transactions.find_by_reference(reference) if reference else None
            if tx and tx.status != "COMPLETED":
                tx.status = "COMPLETED"
                self._transactions.commit()
        return {"status": "success", "event_type": event_type}
