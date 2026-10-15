"""PayPal Payment Gateway adapter integrating with ZenShop PaymentGatewayRegistry."""

from typing import Dict, Any, Optional
from app.core.payment import PaymentGateway, RefundableGateway, PaymentResult
from app.plugins.paypal.service import PayPalClient, PayPalAPIError


class PayPalPaymentGateway(PaymentGateway, RefundableGateway):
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
            return PaymentResult(
                success=False,
                error_message=str(exc),
                raw_response=exc.details,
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
            return PaymentResult(
                success=False,
                error_message=str(exc),
                raw_response=exc.details,
            )
