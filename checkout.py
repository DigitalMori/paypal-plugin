"""PayPal checkout use cases: start a payment session, capture it, place the order.

Security invariants (kept from the original route implementation):
- the charged amount and currency are computed server-side and snapshotted on the transaction;
- only a COMPLETED capture whose amount and currency match the snapshot creates an order;
- order lines always come from the snapshot, never from the capture request (no cart substitution);
- simulated sessions exist only when PayPal is not configured and simulation is allowed (DEBUG);
- provider error details are logged, never returned to the client.
"""

import logging
import time
from typing import Any, Callable, Dict, List, Optional, Protocol, Tuple

from app.core.exceptions import AuthenticationFailedError
from app.plugins.paypal.errors import PayPalCheckoutError, PayPalSessionForbiddenError
from app.plugins.paypal.models import PayPalTransactionORM
from app.plugins.paypal.repository import PayPalTransactionRepository
from app.plugins.paypal.schemas import CapturePayPalOrderRequest, CreatePayPalOrderRequest
from app.plugins.paypal.service import PayPalAPIError, PayPalClient
from app.schemas.order import CreateOrderItemPayload, CreateOrderPayload
from app.schemas.user import UserInternal
from app.services.checkout import CheckoutQuote

logger = logging.getLogger(__name__)

AMOUNT_TOLERANCE = 0.01
MINIMUM_CHARGE = 0.01
_SHIPPING_FIELDS = (
    "shipping_address", "shipping_city", "shipping_postal_code",
    "shipping_name", "shipping_phone", "shipping_email",
)


class ICheckoutQuoter(Protocol):
    def quote(self, items: Any, discount_codes: Any = None) -> CheckoutQuote: ...


class IOrderPlacement(Protocol):
    """The part of the order controller a payment plugin needs (ISP)."""

    def create_order(self, payload: CreateOrderPayload, current_user: UserInternal, trusted_payment: bool = False) -> Any: ...
    def update_status(self, order_id: int, new_status: str, current_user: Optional[UserInternal] = None) -> Any: ...


class PayPalCheckoutService:
    def __init__(
        self,
        client: PayPalClient,
        transactions: PayPalTransactionRepository,
        quoter: ICheckoutQuoter,
        orders: IOrderPlacement,
        order_lookup: Callable[[int], Optional[Any]],
        currency: str,
        allow_simulation: bool,
        clock: Callable[[], float] = time.time,
    ):
        self._client = client
        self._transactions = transactions
        self._quoter = quoter
        self._orders = orders
        self._order_lookup = order_lookup
        # SECURITY: always the store's configured currency; a client-supplied one is ignored.
        self._currency = (currency or "EUR").upper()
        self._allow_simulation = allow_simulation
        self._clock = clock

    # ---- create ------------------------------------------------------------------

    def create_order(
        self,
        request: CreatePayPalOrderRequest,
        user_id: Optional[int],
        return_url: str,
        cancel_url: str,
    ) -> Dict[str, Any]:
        quote = self._quoter.quote(request.items or [], request.discount_codes)
        amount = max(MINIMUM_CHARGE, quote.total)
        order_id, order_status, links, approve_url, simulated = self._start_provider_order(
            amount, request, return_url, cancel_url
        )

        self._transactions.add(PayPalTransactionORM(
            paypal_order_id=order_id,
            user_id=user_id,
            amount=amount,
            currency=self._currency,
            status="CREATED",
            cart_items=[line.snapshot() for line in quote.lines],
            shipping_info={field: getattr(request, field) for field in _SHIPPING_FIELDS},
            discount_codes=request.discount_codes or [],
            customer_notes=request.customer_notes,
            is_pay_in_3=request.is_pay_in_3,
        ))
        self._transactions.commit()

        return {
            "order_id": order_id,
            "amount": amount,
            "currency": self._currency,
            "status": order_status,
            "is_simulated": simulated,
            "environment": "simulation" if simulated else self._client.environment,
            "links": links,
            "approve_url": approve_url,
            "is_pay_in_3": request.is_pay_in_3,
        }

    def _start_provider_order(
        self, amount: float, request: CreatePayPalOrderRequest, return_url: str, cancel_url: str,
    ) -> Tuple[str, str, List[Dict[str, Any]], Optional[str], bool]:
        if not self._client.is_configured:
            if not self._allow_simulation:
                raise PayPalCheckoutError("PayPal is not configured in the current environment.")
            return f"sim_order_{int(self._clock() * 1000)}", "CREATED", [], None, True
        try:
            data = self._client.create_order(
                amount=amount,
                currency=self._currency,
                reference_id=request.reference_id,
                return_url=return_url,
                cancel_url=cancel_url,
                is_pay_in_3=request.is_pay_in_3,
            )
        except PayPalAPIError as exc:
            logger.error("PayPal order creation failed: %s (status: %s, details: %s)", exc, getattr(exc, "status_code", None), getattr(exc, "details", None))
            raise PayPalCheckoutError("Unable to start the PayPal payment. Please try again later.")
        links = data.get("links", [])
        approve_url = next((link.get("href") for link in links if link.get("rel") == "approve"), None)
        return data.get("id"), data.get("status", "CREATED"), links, approve_url, False

    # ---- capture -----------------------------------------------------------------

    def capture_order(self, request: CapturePayPalOrderRequest, current_user: Optional[UserInternal]) -> Dict[str, Any]:
        if not current_user or not current_user.id:
            raise AuthenticationFailedError("Authentication required to complete the order.")

        tx = self._authorized_transaction(request.paypal_order_id, current_user)
        existing = self._completed_order(tx)
        if existing is not None:
            return existing

        # SECURITY: sim_ ids never bypass capture when PayPal is configured.
        simulated = (
            not self._client.is_configured and self._allow_simulation
            and request.paypal_order_id.startswith("sim_")
        )
        capture_id = f"sim_tx_{request.paypal_order_id}" if simulated else self._capture_and_reconcile(tx, request.paypal_order_id)

        payment_method = "PayPal (3 rate)" if (tx.is_pay_in_3 or request.is_pay_in_3) else "PayPal"
        new_order = self._place_order(tx, request, current_user, capture_id, payment_method, simulated)

        tx.status = "COMPLETED"
        tx.capture_id = capture_id
        tx.order_id = new_order.id
        self._transactions.commit()

        return {
            "success": True,
            "order_number": new_order.order_number,
            "order_id": new_order.id,
            "transaction_id": capture_id,
            "payment_method": payment_method,
            "environment": "simulation" if simulated else self._client.environment,
            "is_simulated": simulated,
        }

    def _authorized_transaction(self, paypal_order_id: str, user: UserInternal) -> PayPalTransactionORM:
        tx = self._transactions.get_by_paypal_order_id(paypal_order_id)
        if not tx:
            raise PayPalCheckoutError("PayPal transaction not found or not linked to any valid checkout session.")
        if tx.user_id is not None and tx.user_id != user.id:
            raise PayPalSessionForbiddenError("Unauthorized access: the PayPal session belongs to another user.")
        if tx.user_id is None:
            tx.user_id = user.id
        return tx

    def _completed_order(self, tx: PayPalTransactionORM) -> Optional[Dict[str, Any]]:
        """Idempotency: a session already turned into an order returns that order."""
        if tx.status != "COMPLETED" or not tx.order_id:
            return None
        order = self._order_lookup(tx.order_id)
        if not order:
            return None
        return {
            "success": True,
            "order_number": order.order_number,
            "order_id": order.id,
            "transaction_id": tx.capture_id or f"tx_{tx.paypal_order_id}",
            "payment_method": order.payment_method,
            "environment": self._client.environment if self._client.is_configured else "simulation",
            "is_simulated": not self._client.is_configured,
            "idempotent": True,
        }

    def _capture_and_reconcile(self, tx: PayPalTransactionORM, paypal_order_id: str) -> str:
        """Capture with PayPal; only a COMPLETED capture matching the snapshot is accepted."""
        try:
            data = self._client.capture_order(paypal_order_id)
        except PayPalAPIError as exc:
            logger.error("PayPal capture failed for order %s: %s (status: %s, details: %s)", paypal_order_id, exc, getattr(exc, "status_code", None), getattr(exc, "details", None))
            raise PayPalCheckoutError("Unable to complete the PayPal payment. Check your account status or try again.")

        capture_status = data.get("status")
        # ONLY COMPLETED is acceptable. APPROVED is explicitly rejected.
        if capture_status != "COMPLETED":
            logger.warning("PayPal capture status not COMPLETED for %s: %s", paypal_order_id, capture_status)
            raise PayPalCheckoutError(
                f"PayPal transaction not completed (status: {capture_status}). Only the COMPLETED status is considered valid."
            )

        units = data.get("purchase_units", [])
        captures = units[0].get("payments", {}).get("captures", []) if units else []
        if not captures:
            logger.error("PayPal response missing purchase_units/captures for order %s: %s", paypal_order_id, data)
            raise PayPalCheckoutError("Invalid response from the payment provider.")

        first = captures[0]
        if first.get("status") != "COMPLETED":
            logger.warning("PayPal first capture status not COMPLETED for %s: %s", paypal_order_id, first.get("status"))
            raise PayPalCheckoutError("PayPal payment capture not completed.")

        amount_info = first.get("amount", {})
        captured_value = float(amount_info.get("value", 0.0))
        captured_currency = (amount_info.get("currency_code") or "").upper()
        if abs(captured_value - float(tx.amount)) > AMOUNT_TOLERANCE:
            logger.error("Amount mismatch for order %s: captured %s %s vs expected %s %s", paypal_order_id, captured_value, captured_currency, tx.amount, tx.currency)
            raise PayPalCheckoutError("Amount reconciliation failed: the paid amount does not match the expected order.")
        if captured_currency != tx.currency.upper():
            logger.error("Currency mismatch for order %s: captured %s vs expected %s", paypal_order_id, captured_currency, tx.currency)
            raise PayPalCheckoutError("Currency reconciliation failed: the currency does not match the expected order.")
        return first.get("id", f"tx_{paypal_order_id}")

    def _place_order(
        self,
        tx: PayPalTransactionORM,
        request: CapturePayPalOrderRequest,
        user: UserInternal,
        capture_id: str,
        payment_method: str,
        simulated: bool,
    ) -> Any:
        payload = self._order_payload(tx, request, capture_id, payment_method, simulated)
        try:
            new_order = self._orders.create_order(payload=payload, current_user=user, trusted_payment=True)
            # SECURITY: mark as processing only when the order total matches the captured amount;
            # otherwise leave it pending for manual review instead of shipping unpaid goods.
            order_total = float(getattr(new_order, "total_amount", 0.0) or 0.0)
            if abs(order_total - float(tx.amount)) <= AMOUNT_TOLERANCE:
                self._orders.update_status(order_id=new_order.id, new_status="processing", current_user=user)
            else:
                logger.error(
                    "PayPal order %s: captured %s %s but order %s totals %s. Order left pending for manual review.",
                    request.paypal_order_id, tx.amount, tx.currency, new_order.order_number, order_total,
                )
        except Exception as exc:
            logger.error("Internal order registration failed after PayPal capture %s: %s", capture_id, exc, exc_info=True)
            raise PayPalCheckoutError("An error occurred while recording the order.")
        return new_order

    def _order_payload(
        self,
        tx: PayPalTransactionORM,
        request: CapturePayPalOrderRequest,
        capture_id: str,
        payment_method: str,
        simulated: bool,
    ) -> CreateOrderPayload:
        # SECURITY: lines come exclusively from the snapshot taken at session creation.
        if not tx.cart_items:
            raise PayPalCheckoutError("No items linked to the PayPal transaction.")
        items = [
            CreateOrderItemPayload(
                product_id=it["product_id"],
                quantity=it["quantity"],
                variant_id=it.get("variant_id"),
                variant_name=it.get("variant_name"),
                size_value=it.get("size_value"),
            )
            for it in tx.cart_items
        ]
        notes = tx.customer_notes or request.customer_notes or ""
        prefix = "[Simulation]" if simulated else f"[PayPal TxID: {capture_id} ({self._client.environment.upper()})]"
        shipping = tx.shipping_info or {}
        return CreateOrderPayload(
            items=items,
            **{field: shipping.get(field) or getattr(request, field) for field in _SHIPPING_FIELDS},
            payment_method=payment_method,
            payment_reference=capture_id,
            discount_codes=tx.discount_codes or request.discount_codes,
            customer_notes=f"{prefix} {notes}".strip(),
        )
