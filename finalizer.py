"""Turns a captured PayPal session into exactly one ZenShop order (SRP, shared by capture and webhook).

Invariants:
- the session row is locked while the order is created, and an existing order (linked to the session
  or carrying the same capture id as payment reference) is reused: the operation is idempotent, so a
  webhook racing the browser capture can never create a second order or leave a paid session orphaned;
- order lines always come from the snapshot taken at session creation, never from the client.
"""

import logging
from typing import Any, Callable, Optional, Protocol

from app.plugins.paypal.errors import PayPalCheckoutError
from app.plugins.paypal.models import PayPalTransactionORM
from app.plugins.paypal.reconciliation import AMOUNT_TOLERANCE
from app.schemas.order import CreateOrderPayload
from app.schemas.user import UserInternal
from app.services.checkout.payment_session import (
    SHIPPING_FIELDS as _SHIPPING_FIELDS,
    base_amount_of,
    delivery_fields as _delivery_fields,
    order_charge_of,
    order_items_from_snapshot,
)

logger = logging.getLogger(__name__)

STATUS_CAPTURED = "CAPTURED"    # money taken by PayPal, ZenShop order not yet created
STATUS_COMPLETED = "COMPLETED"  # money taken and order created (tx.order_id is set)
SIMULATED_CAPTURE_PREFIX = "sim_tx_"
__all__ = ["_SHIPPING_FIELDS", "_delivery_fields"]  # re-exported for existing importers


class IOrderPlacement(Protocol):
    """The part of the order controller a payment plugin needs (ISP)."""

    def create_order(self, payload: CreateOrderPayload, current_user: UserInternal, trusted_payment: bool = False) -> Any: ...
    def update_status(self, order_id: int, new_status: str, current_user: Optional[UserInternal] = None) -> Any: ...


class ITransactionStore(Protocol):
    """Persistence the finalizer needs for PayPal sessions (ISP)."""

    def lock(self, tx: PayPalTransactionORM) -> PayPalTransactionORM: ...
    def commit(self) -> None: ...


WALLET_PAYMENT_METHODS = {"google_pay": "Google Pay (PayPal)"}


def payment_method_for(tx: Any, fallback: Optional[Any] = None) -> str:
    wallet = (getattr(tx, "shipping_info", None) or {}).get("wallet")
    if wallet in WALLET_PAYMENT_METHODS:
        return WALLET_PAYMENT_METHODS[wallet]
    return "PayPal (3 rate)" if (tx.is_pay_in_3 or getattr(fallback, "is_pay_in_3", False)) else "PayPal"


class PayPalOrderFinalizer:
    def __init__(
        self,
        transactions: ITransactionStore,
        orders: IOrderPlacement,
        order_lookup: Callable[[int], Optional[Any]],
        order_by_payment_reference: Callable[[str], Optional[Any]],
        environment: str,
    ):
        self._transactions = transactions
        self._orders = orders
        self._order_lookup = order_lookup
        self._order_by_payment_reference = order_by_payment_reference
        self._environment = environment

    def record_capture(self, tx: PayPalTransactionORM, capture_id: str) -> PayPalTransactionORM:
        """Durably note that PayPal took the money, before any order is created."""
        tx = self._transactions.lock(tx)
        if tx.status != STATUS_COMPLETED:
            tx.status = STATUS_CAPTURED
            tx.capture_id = capture_id
        self._transactions.commit()
        return tx

    def finalize_captured_transaction(
        self, tx: PayPalTransactionORM, user: UserInternal, fallback: Optional[Any] = None,
    ) -> Any:
        """Return the order of a captured session, creating it at most once."""
        tx = self._transactions.lock(tx)
        if not tx.capture_id:
            raise PayPalCheckoutError("The PayPal payment has not been captured yet.")

        existing = self._existing_order(tx)
        if existing is not None:
            self._complete(tx, existing.id)
            return existing

        order = self._place_order(tx, user, fallback)
        self._complete(tx, order.id)
        return order

    # ---- internals -----------------------------------------------------------------

    def _existing_order(self, tx: PayPalTransactionORM) -> Optional[Any]:
        if tx.order_id:
            order = self._order_lookup(tx.order_id)
            if order is not None:
                return order
        # An order created before a crash (same capture, session not yet linked) is reused.
        return self._order_by_payment_reference(tx.capture_id)

    def _complete(self, tx: PayPalTransactionORM, order_id: int) -> None:
        tx.status = STATUS_COMPLETED
        tx.order_id = order_id
        self._transactions.commit()

    def _place_order(self, tx: PayPalTransactionORM, user: UserInternal, fallback: Optional[Any]) -> Any:
        payload = self._order_payload(tx, fallback)
        try:
            new_order = self._orders.create_order(payload=payload, current_user=user, trusted_payment=True)
            # SECURITY: mark as processing only when the order total matches the captured amount
            # (compared in the base currency the order is priced in); otherwise leave it pending
            # for manual review instead of shipping unpaid goods.
            order_total = float(getattr(new_order, "total_amount", 0.0) or 0.0)
            if abs(order_total - base_amount_of(tx)) <= AMOUNT_TOLERANCE:
                self._orders.update_status(order_id=new_order.id, new_status="processing", current_user=user)
            else:
                logger.error(
                    "PayPal order %s: captured %s %s but order %s totals %s. Order left pending for manual review.",
                    tx.paypal_order_id, tx.amount, tx.currency, new_order.order_number, order_total,
                )
        except Exception as exc:
            logger.error("Internal order registration failed after PayPal capture %s: %s", tx.capture_id, exc, exc_info=True)
            tx.status = "REFUND_PENDING"
            self._transactions.commit()
            raise PayPalCheckoutError("An error occurred while recording the order.")
        return new_order

    def _order_payload(self, tx: PayPalTransactionORM, fallback: Optional[Any]) -> CreateOrderPayload:
        # SECURITY: lines come exclusively from the snapshot taken at session creation.
        if not tx.cart_items:
            raise PayPalCheckoutError("No items linked to the PayPal transaction.")
        items = order_items_from_snapshot(tx.cart_items)
        simulated = tx.capture_id.startswith(SIMULATED_CAPTURE_PREFIX)
        notes = tx.customer_notes or getattr(fallback, "customer_notes", None) or ""
        prefix = "[Simulation]" if simulated else f"[PayPal TxID: {tx.capture_id} ({self._environment.upper()})]"
        shipping = tx.shipping_info or {}
        return CreateOrderPayload(
            items=items,
            **_delivery_fields(shipping, fallback),
            payment_method=payment_method_for(tx, fallback),
            payment_reference=tx.capture_id,
            discount_codes=tx.discount_codes or None,
            customer_notes=f"{prefix} {notes}".strip(),
            charge=order_charge_of(tx),
        )
