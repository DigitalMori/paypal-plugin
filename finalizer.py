"""Turns a captured PayPal session into exactly one ZenShop order (SRP, shared by capture, wallet and webhook).

Invariants (same as the Stripe plugin):
- the session row is locked while the order is created, and an existing order (linked to the session or
  carrying the same capture id as payment reference, and owned by the session's customer) is reused: a
  webhook racing the browser capture never creates a second order or leaves a paid session orphaned;
- order lines and delivery details always come from the snapshot taken at session creation, never from
  the client request that triggers the capture;
- a session settles exactly one capture, and a refunded, disputed or refund-pending session never gets
  an order;
- when the order cannot be created after the money was taken, the capture is refunded automatically
  (unless the order was committed anyway).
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

STATUS_CREATED = "CREATED"
STATUS_CAPTURED = "CAPTURED"    # money taken by PayPal, ZenShop order not yet created
STATUS_COMPLETED = "COMPLETED"  # money taken and order created (tx.order_id is set)
STATUS_AUTHORIZED = "AUTHORIZED"  # money held (``capture_id`` is then the authorization id), order created: captured when it ships
STATUS_VOIDED = "VOIDED"        # the authorization was released (order cancelled): the customer was never charged
STATUS_REFUND_PENDING = "REFUND_PENDING"  # order creation failed and the automatic refund did not go through
STATUS_REFUNDED = "REFUNDED"
STATUS_DISPUTED = "DISPUTED"    # chargeback opened before any order existed: it must never get one
TERMINAL_NON_COMPLETABLE_STATUSES = frozenset({STATUS_REFUNDED, STATUS_REFUND_PENDING, STATUS_DISPUTED, STATUS_VOIDED})
# Order statuses whose goods have not left the store yet: a refund/dispute can still stop fulfilment.
UNFULFILLED_ORDER_STATUSES = frozenset({"pending", "processing"})
# Orders a return already refunded or cancelled: a refund event of the provider has nothing left to change.
REFUND_RECORDED_ORDER_STATUSES = frozenset({"refunded", "partially_refunded", "cancelled"})
# Marks (in the session snapshot) an order created with intent AUTHORIZE: the money is held, not taken.
AUTHORIZE_KEY = "authorize_only"
SIMULATED_CAPTURE_PREFIX = "sim_tx_"
SIMULATED_SESSION_PREFIXES = ("sim_", "SIMGP")
# CreateOrderPayload.customer_notes limit: the payment prefix plus the customer's notes must fit in it.
MAX_ORDER_NOTES_LENGTH = 2000
NOT_COMPLETABLE_MESSAGE = "This PayPal payment has been refunded or disputed and cannot be completed."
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
    """The order's payment method label, from the session snapshot only (``fallback`` is ignored)."""
    wallet = (getattr(tx, "shipping_info", None) or {}).get("wallet")
    if wallet in WALLET_PAYMENT_METHODS:
        return WALLET_PAYMENT_METHODS[wallet]
    return "PayPal (3 rate)" if getattr(tx, "is_pay_in_3", False) else "PayPal"


def is_simulated_capture(capture_id: Optional[str]) -> bool:
    return str(capture_id or "").startswith(SIMULATED_CAPTURE_PREFIX)


class PayPalOrderFinalizer:
    def __init__(
        self,
        transactions: ITransactionStore,
        orders: IOrderPlacement,
        order_lookup: Callable[[int], Optional[Any]],
        order_by_payment_reference: Callable[[str], Optional[Any]],
        environment: str,
        refund_capture: Optional[Callable[[str], Any]] = None,
        allow_simulation: bool = False,
    ):
        self._transactions = transactions
        self._orders = orders
        self._order_lookup = order_lookup
        self._order_by_payment_reference = order_by_payment_reference
        self._environment = environment
        self._refund_capture = refund_capture
        self._allow_simulation = allow_simulation

    def _ensure_simulation_allowed(self, tx: PayPalTransactionORM, capture_id: Optional[str]) -> None:
        """A simulated capture settles nothing unless simulation is enabled in this deployment."""
        if self._allow_simulation:
            return
        if is_simulated_capture(capture_id) or str(tx.paypal_order_id or "").startswith(SIMULATED_SESSION_PREFIXES):
            raise PayPalCheckoutError("Simulated payments are not enabled in the current environment.")

    def record_capture(self, tx: PayPalTransactionORM, capture_id: str, authorized: bool = False) -> PayPalTransactionORM:
        """Durably note that PayPal took (or, ``authorized``, holds) the money, before any order is created."""
        self._ensure_simulation_allowed(tx, capture_id)
        tx = self._transactions.lock(tx)
        if tx.status in TERMINAL_NON_COMPLETABLE_STATUSES:
            self._transactions.commit()
            raise PayPalCheckoutError(NOT_COMPLETABLE_MESSAGE)
        if tx.capture_id and tx.capture_id != capture_id:
            # A session settles exactly one capture: never re-point it to another payment.
            logger.critical(
                "PayPal session %s already records capture %s; refusing to replace it with %s.",
                tx.paypal_order_id, tx.capture_id, capture_id,
            )
            self._transactions.commit()
            raise PayPalCheckoutError("Invalid response from the payment provider.")
        if tx.status != STATUS_COMPLETED and not (tx.status == STATUS_AUTHORIZED and tx.order_id):
            tx.status = STATUS_AUTHORIZED if authorized else STATUS_CAPTURED
            tx.capture_id = capture_id
        self._transactions.commit()
        return tx

    def finalize_captured_transaction(self, tx: PayPalTransactionORM, user: UserInternal, fallback: Optional[Any] = None) -> Any:
        """Return the order of a captured session, creating it at most once.

        ``fallback`` is accepted for compatibility and ignored: the order comes from the snapshot only.
        """
        tx = self._transactions.lock(tx)
        if tx.status in TERMINAL_NON_COMPLETABLE_STATUSES:
            self._transactions.commit()
            raise PayPalCheckoutError(NOT_COMPLETABLE_MESSAGE)
        if not tx.capture_id:
            raise PayPalCheckoutError("The PayPal payment has not been captured yet.")
        self._ensure_simulation_allowed(tx, tx.capture_id)

        existing = self._existing_order(tx)
        if existing is not None:
            self._complete(tx, existing.id)
            return existing

        order = self._place_order(tx, user)
        self._complete(tx, order.id)
        return order

    # ---- after-payment events (refunds, reversals and disputes made outside the checkout) ------

    def payment_refunded(self, tx: PayPalTransactionORM, fully: bool) -> None:
        """PayPal returned money of a session: stop fulfilment of its order when nothing shipped yet."""
        tx = self._transactions.lock(tx)
        if not fully:
            logger.critical(
                "PayPal capture %s (session %s, order %s) was partially refunded outside ZenShop. Manual review required.",
                tx.capture_id, tx.paypal_order_id, tx.order_id,
            )
            self._transactions.commit()
            return
        tx.status = STATUS_REFUNDED
        self._transactions.commit()
        self._hold_order(tx, "cancelled", "fully refunded or reversed")

    def payment_disputed(self, tx: PayPalTransactionORM) -> None:
        """A dispute was opened: put an unshipped order back to pending; without an order, never create one."""
        tx = self._transactions.lock(tx)
        if not tx.order_id and tx.status not in TERMINAL_NON_COMPLETABLE_STATUSES:
            tx.status = STATUS_DISPUTED
        self._transactions.commit()
        self._hold_order(tx, "pending", "disputed")

    def _hold_order(self, tx: PayPalTransactionORM, new_status: str, reason: str) -> None:
        order = self._order_lookup(tx.order_id) if tx.order_id else None
        if order is None:
            logger.critical("PayPal capture %s (session %s) was %s; no ZenShop order is linked.", tx.capture_id, tx.paypal_order_id, reason)
            return
        label = getattr(order, "order_number", order.id)
        current = str(getattr(order, "status", "") or "").lower()
        if new_status == "cancelled" and current in REFUND_RECORDED_ORDER_STATUSES:
            logger.info("PayPal capture %s was %s: order %s is already '%s' (refund made through ZenShop).", tx.capture_id, reason, label, current)
            return
        if current not in UNFULFILLED_ORDER_STATUSES:
            logger.critical(
                "PayPal capture %s was %s but order %s is already '%s'. Manual review required.",
                tx.capture_id, reason, label, current,
            )
            return
        if current != new_status:
            try:
                self._orders.update_status(order_id=order.id, new_status=new_status)
            except Exception as exc:
                logger.critical(
                    "PayPal capture %s was %s; moving order %s to '%s' FAILED: %s. Manual review required.",
                    tx.capture_id, reason, label, new_status, exc, exc_info=True,
                )
                return
        logger.critical("PayPal capture %s was %s: order %s set to '%s'.", tx.capture_id, reason, label, new_status)

    # ---- internals -----------------------------------------------------------------

    def _existing_order(self, tx: PayPalTransactionORM) -> Optional[Any]:
        if tx.order_id:
            order = self._order_lookup(tx.order_id)
            if order is not None:
                return order
        # An order created before a crash (same capture, session not yet linked) is reused.
        return self._owned_order_by_reference(tx)

    def _owned_order_by_reference(self, tx: PayPalTransactionORM) -> Optional[Any]:
        """The order carrying this capture id, only if it belongs to the session's owner."""
        order = self._order_by_payment_reference(tx.capture_id)
        if order is None:
            return None
        owner = getattr(order, "user_id", None)
        if owner is not None and owner != tx.user_id:
            logger.critical(
                "Order %s carries PayPal capture %s but belongs to user %s, not to session owner %s. Manual review required.",
                getattr(order, "order_number", getattr(order, "id", "?")), tx.capture_id, owner, tx.user_id,
            )
            raise PayPalCheckoutError("An error occurred while recording the order.")
        return order

    def _complete(self, tx: PayPalTransactionORM, order_id: int) -> None:
        if tx.status != STATUS_AUTHORIZED:  # a held payment stays so until the order ships and it is captured
            tx.status = STATUS_COMPLETED
        tx.order_id = order_id
        self._transactions.commit()

    def _place_order(self, tx: PayPalTransactionORM, user: UserInternal) -> Any:
        try:
            # Built inside the try: a payload the core rejects must refund the payment, not strand it.
            payload = self._order_payload(tx)
            new_order = self._orders.create_order(payload=payload, current_user=user, trusted_payment=True)
        except Exception as exc:
            logger.error("Internal order registration failed after PayPal capture %s: %s", tx.capture_id, exc, exc_info=True)
            rollback = getattr(self._transactions, "rollback", None)
            if callable(rollback):
                rollback()
            tx = self._transactions.lock(tx)
            # create_order commits before reloading/publishing: an order that exists must not be refunded.
            committed = self._owned_order_by_reference(tx)
            if committed is not None:
                logger.warning(
                    "Order %s was committed for PayPal capture %s despite the error; keeping it, no refund issued.",
                    getattr(committed, "order_number", committed.id), tx.capture_id,
                )
                return self._mark_processing_if_matching(tx, committed, user)
            refunded = self._try_auto_refund(tx)
            tx.status = STATUS_REFUNDED if refunded else STATUS_REFUND_PENDING
            self._transactions.commit()
            if refunded:
                raise PayPalCheckoutError("An error occurred while recording the order. Your payment has been automatically refunded.")
            raise PayPalCheckoutError("An error occurred while recording the order.")
        return self._mark_processing_if_matching(tx, new_order, user)

    def _mark_processing_if_matching(self, tx: PayPalTransactionORM, new_order: Any, user: UserInternal) -> Any:
        # SECURITY: processing only when the order total matches the captured amount (base currency);
        # otherwise leave it pending for manual review instead of shipping unpaid goods.
        order_total = float(getattr(new_order, "total_amount", 0.0) or 0.0)
        if abs(order_total - base_amount_of(tx)) <= AMOUNT_TOLERANCE:
            try:
                self._orders.update_status(order_id=new_order.id, new_status="processing", current_user=user)
            except Exception as exc:
                logger.error(
                    "Order %s created for PayPal capture %s, but status update to 'processing' failed: %s. Left pending for manual review.",
                    getattr(new_order, "order_number", new_order.id), tx.capture_id, exc, exc_info=True,
                )
        else:
            logger.error(
                "PayPal order %s: captured %s %s but order %s totals %s. Order left pending for manual review.",
                tx.paypal_order_id, tx.amount, tx.currency, getattr(new_order, "order_number", new_order.id), order_total,
            )
        return new_order

    def _try_auto_refund(self, tx: PayPalTransactionORM) -> bool:
        """Refund the capture automatically when the order cannot be created after the money was taken."""
        if not self._refund_capture or not tx.capture_id or is_simulated_capture(tx.capture_id):
            return False
        try:
            self._refund_capture(tx.capture_id)
            logger.warning("Automatic PayPal refund issued for capture %s (session %s).", tx.capture_id, tx.paypal_order_id)
            return True
        except Exception as refund_exc:
            logger.critical(
                "Automatic PayPal refund FAILED for capture %s (session %s): %s. Manual refund required.",
                tx.capture_id, tx.paypal_order_id, type(refund_exc).__name__,
            )
            return False

    def _order_payload(self, tx: PayPalTransactionORM) -> CreateOrderPayload:
        # SECURITY: lines and delivery details come exclusively from the snapshot taken at session creation.
        if not tx.cart_items:
            raise PayPalCheckoutError("No items linked to the PayPal transaction.")
        simulated = is_simulated_capture(tx.capture_id)
        prefix = "[Simulation]" if simulated else f"[PayPal TxID: {tx.capture_id} ({str(self._environment or '').upper()})]"
        return CreateOrderPayload(
            items=order_items_from_snapshot(tx.cart_items),
            **_delivery_fields(tx.shipping_info or {}),
            payment_method=payment_method_for(tx),
            payment_reference=tx.capture_id,
            discount_codes=tx.discount_codes or None,
            customer_notes=_order_notes(prefix, tx.customer_notes),
            charge=order_charge_of(tx),
        )


def _order_notes(prefix: str, notes: Optional[str]) -> str:
    """The payment prefix followed by the customer's notes, truncated to the order notes limit."""
    return f"{prefix} {notes or ''}".strip()[:MAX_ORDER_NOTES_LENGTH]
