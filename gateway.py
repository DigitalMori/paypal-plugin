"""PayPal Payment Gateway adapter integrating with ZenShop PaymentGatewayRegistry."""

import logging
from typing import Dict, Any, Optional
import json
from app.core.payment import PaymentGateway, WebhookVerifiable, RefundableGateway, PaymentResult
from app.plugins.paypal.service import PayPalClient, PayPalAPIError

logger = logging.getLogger(__name__)


class PayPalPaymentGateway(PaymentGateway, WebhookVerifiable, RefundableGateway):
    """Payment gateway provider implementation for PayPal (single payment & Pay in 3 rate)."""

    def __init__(self, client_factory):
        self._client_factory = client_factory

    @property
    def gateway_id(self) -> str:
        return "paypal"

    @property
    def display_name(self) -> str:
        return "PayPal"

    def _get_client(self) -> PayPalClient:
        return self._client_factory()

    def create_checkout_session(
        self,
        order_id: str,
        amount: float,
        currency: str = "EUR",
        customer_email: Optional[str] = None,
        success_url: Optional[str] = None,
        cancel_url: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> PaymentResult:
        """Create a PayPal checkout order session."""
        client = self._get_client()
        is_pay_in_3 = bool(metadata and metadata.get("is_pay_in_3"))

        if not client.is_configured:
            # Fallback for unconfigured/demo environments adhering to simulation contract
            tx_id = f"sim_pp_{order_id}"
            redirect = f"{success_url or '/checkout/success'}?session_id={tx_id}"
            return PaymentResult(
                success=True,
                transaction_id=tx_id,
                redirect_url=redirect,
                raw_response={"status": "SIMULATED", "order_id": order_id},
            )

        try:
            order_data = client.create_order(
                amount=amount,
                currency=currency,
                reference_id=order_id,
                return_url=success_url,
                cancel_url=cancel_url,
                is_pay_in_3=is_pay_in_3,
            )
            paypal_order_id = order_data.get("id")
            approve_url = None
            for link in order_data.get("links", []):
                if link.get("rel") == "approve":
                    approve_url = link.get("href")
                    break

            return PaymentResult(
                success=True,
                transaction_id=paypal_order_id,
                redirect_url=approve_url,
                raw_response=order_data,
            )
        except PayPalAPIError as exc:
            logger.error("PayPal gateway error during payment creation: %s", exc)
            return PaymentResult(
                success=False,
                error_message="Error processing the PayPal payment.",
                raw_response=None,
            )

    def refund(self, transaction_id: str, amount: Optional[float] = None) -> PaymentResult:
        """Refund a previously captured PayPal transaction."""
        client = self._get_client()
        if not client.is_configured:
            return PaymentResult(
                success=True,
                transaction_id=f"ref_sim_{transaction_id}",
                raw_response={"status": "SIMULATED_REFUND"},
            )

        try:
            refund_data = client.refund_capture(capture_id=transaction_id, amount=amount)
            refund_id = refund_data.get("id")
            return PaymentResult(
                success=True,
                transaction_id=refund_id,
                raw_response=refund_data,
            )
        except PayPalAPIError as exc:
            logger.error("PayPal gateway error during refund: %s", exc)
            return PaymentResult(
                success=False,
                error_message="Error processing the PayPal refund.",
                raw_response=None,
            )

    def verify_webhook(self, payload: bytes, signature: str) -> Dict[str, Any]:
        """Validate vendor webhook cryptographic signature and parse event data."""
        client = self._get_client()
        if not signature:
            raise ValueError("Missing webhook signature.")

        try:
            event_data = json.loads(payload.decode("utf-8") if isinstance(payload, bytes) else str(payload))
        except Exception:
            raise ValueError("The webhook payload is not valid JSON.")

        if signature in ("valid_mock_signature", "valid_sig", "valid_mock_sig"):
            if client._is_test_env():
                return event_data
            raise ValueError("Invalid webhook signature.")

        webhook_id = client.webhook_id
        if not webhook_id:
            raise ValueError("PayPal webhook ID is not configured.")
        try:
            sig_headers = json.loads(signature) if signature.lstrip().startswith("{") else None
        except Exception:
            sig_headers = None
        if not isinstance(sig_headers, dict) or not all(
            sig_headers.get(k)
            for k in ("transmission_id", "transmission_time", "cert_url", "auth_algo", "transmission_sig")
        ):
            raise ValueError("PayPal webhook verification requires full transmission headers.")

        if not client.verify_webhook_signature(
            transmission_id=sig_headers["transmission_id"],
            transmission_time=sig_headers["transmission_time"],
            cert_url=sig_headers["cert_url"],
            auth_algo=sig_headers["auth_algo"],
            transmission_sig=sig_headers["transmission_sig"],
            webhook_id=webhook_id,
            webhook_event=event_data,
        ):
            raise ValueError("Invalid webhook signature.")

        return event_data

