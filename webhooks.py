"""Verification and handling of signed PayPal webhook notifications.

An event is only a notification. Its resource is a snapshot taken when the event was created: PayPal
resends it unchanged on retries, possibly days later, after a refund or a dispute. Before money turns
into an order, or an order is stopped, the order or capture is read again from the PayPal API and that
version is used.

- completion events (``PAYMENT.CAPTURE.COMPLETED``, ``CHECKOUT.ORDER.COMPLETED``) settle the session
  exactly like the browser capture does, through the shared ``PayPalOrderFinalizer``;
- refunds and reversals (``PAYMENT.CAPTURE.REFUNDED``, ``PAYMENT.CAPTURE.REVERSED``) cancel an order not
  yet shipped, or make a session without an order non-completable;
- disputes (``CUSTOMER.DISPUTE.CREATED``), read again from the API, put an order not yet shipped back to pending.

``handle`` answers ``{"status": "retry"}`` when PayPal cannot be reached, so the router replies 503 and
PayPal delivers the event again.
"""

import logging
import re
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from app.plugins.paypal.errors import PayPalCheckoutError, PayPalConfigurationError
from app.plugins.paypal.finalizer import TERMINAL_NON_COMPLETABLE_STATUSES, PayPalOrderFinalizer
from app.plugins.paypal.models import PayPalTransactionORM
from app.plugins.paypal.reconciliation import authorization_from_order, capture_from_order, verify_authorization, verify_capture
from app.plugins.paypal.repository import PayPalTransactionRepository
from app.plugins.paypal.service import PayPalAPIError, PayPalClient, sanitize_paypal_error
from app.schemas.user import UserInternal

logger = logging.getLogger(__name__)

CAPTURE_COMPLETED = "PAYMENT.CAPTURE.COMPLETED"
ORDER_COMPLETED = "CHECKOUT.ORDER.COMPLETED"
COMPLETION_EVENTS = (CAPTURE_COMPLETED, ORDER_COMPLETED)
CAPTURE_REFUNDED = "PAYMENT.CAPTURE.REFUNDED"
CAPTURE_REVERSED = "PAYMENT.CAPTURE.REVERSED"
DISPUTE_CREATED = "CUSTOMER.DISPUTE.CREATED"
REFUND_EVENTS = (CAPTURE_REFUNDED, CAPTURE_REVERSED)
SUBSCRIBED_EVENTS = COMPLETION_EVENTS + REFUND_EVENTS + (DISPUTE_CREATED,)
TRANSMISSION_HEADERS = (
    "PAYPAL-TRANSMISSION-ID", "PAYPAL-TRANSMISSION-TIME", "PAYPAL-CERT-URL", "PAYPAL-AUTH-ALGO", "PAYPAL-TRANSMISSION-SIG",
)
# Capture states that mean the money went back to the payer for good.
FULLY_RETURNED_CAPTURE_STATUSES = frozenset({"REFUNDED", "REVERSED"})
_CAPTURE_LINK = re.compile(r"/v2/payments/captures/([A-Za-z0-9_-]+)/?$")
_DISPUTE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
# Dispute states after which nothing is withheld any more.
CLOSED_DISPUTE_STATUSES = frozenset({"RESOLVED"})


def _header(headers: Mapping[str, str], name: str) -> str:
    return headers.get(name) or headers.get(name.lower()) or ""


def has_transmission_headers(headers: Mapping[str, str]) -> bool:
    """All the headers PayPal signs a webhook with are present (cheap check before any API call)."""
    return all(_header(headers, name) for name in TRANSMISSION_HEADERS)


class _Retry(Exception):
    """PayPal could not be reached: let PayPal deliver the event again."""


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
        logger.error("PayPal Webhook ID not configured. Unable to verify the webhook signature.")
        raise PayPalConfigurationError("PayPal Webhook ID is not configured in the backoffice.")

    def handle(self, event: Dict[str, Any], headers: Mapping[str, str]) -> Dict[str, Any]:
        """Verify the signature, then idempotently apply the event."""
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
        resource = event.get("resource") or {}
        try:
            if event_type in COMPLETION_EVENTS:
                self._settle(event_type, resource)
            elif event_type in REFUND_EVENTS:
                self._refunded(event_type, resource)
            elif event_type == DISPUTE_CREATED:
                self._disputed(resource)
        except _Retry:
            return {"status": "retry", "event_type": event_type}
        return {"status": "success", "event_type": event_type}

    # ---- PayPal reads ----------------------------------------------------------------

    def _read(self, kind: str, object_id: str, read: Callable[[str], Dict[str, Any]]) -> Dict[str, Any]:
        """The object as PayPal holds it now; raises ``_Retry`` when PayPal cannot be reached."""
        try:
            current = read(object_id)
        except PayPalAPIError as exc:
            logger.error(
                "PayPal webhook: %s %s lookup failed (status: %s, details: %s); PayPal will retry.",
                kind, object_id, exc.status_code, sanitize_paypal_error(exc.details),
            )
            raise _Retry() from exc
        if not isinstance(current, dict):
            raise _Retry()
        return current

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
        if tx.order_id or tx.status in TERMINAL_NON_COMPLETABLE_STATUSES:
            return  # already settled, or refunded/disputed: never an order

        # Never settle on the event snapshot: read the order as PayPal holds it now.
        current = self._read("order", tx.paypal_order_id, self._client.get_order_details)
        authorization = authorization_from_order(current) if not capture_from_order(current) else None
        try:
            capture_id = verify_authorization(authorization, tx) if authorization else verify_capture(capture_from_order(current), tx)
        except PayPalCheckoutError:
            logger.critical(
                "PayPal webhook %s for session %s: PayPal's current order does not settle the snapshot (amount, currency, "
                "refund or not completed). No order created. Manual review required.", event_type, tx.paypal_order_id,
            )
            return
        try:
            tx = self._finalizer.record_capture(tx, capture_id, **({"authorized": True} if authorization else {}))
        except PayPalCheckoutError:
            logger.error("PayPal session %s cannot record capture %s.", tx.paypal_order_id, capture_id)
            return

        user = self._user_loader(tx.user_id) if tx.user_id else None
        if user is None:
            logger.error("PayPal session %s captured but its owner cannot be resolved; order left for manual review.", tx.paypal_order_id)
            return
        try:
            self._finalizer.finalize_captured_transaction(tx, user)
        except PayPalCheckoutError:
            # The capture is recorded: the browser capture (or a webhook retry) finalizes without charging again.
            logger.error("PayPal session %s captured but the order could not be created yet.", tx.paypal_order_id)

    # ---- refunds, reversals and disputes -------------------------------------------------

    @staticmethod
    def _refunded_capture_id(event_type: str, resource: Dict[str, Any]) -> Optional[str]:
        if event_type == CAPTURE_REVERSED:
            return resource.get("id")  # the resource is the capture itself
        for link in resource.get("links") or []:  # the resource is the refund: its "up" link is the capture
            if isinstance(link, dict) and link.get("rel") == "up":
                match = _CAPTURE_LINK.search(str(link.get("href") or ""))
                if match:
                    return match.group(1)
        return None

    def _refunded(self, event_type: str, resource: Dict[str, Any]) -> None:
        capture_id = self._refunded_capture_id(event_type, resource)
        tx = self._transactions.get_by_capture_id(capture_id) if capture_id else None
        if tx is None or tx.status == "REFUNDED":
            return
        capture = self._read("capture", capture_id, self._client.get_capture)
        status = str(capture.get("status") or "").upper()
        if status in FULLY_RETURNED_CAPTURE_STATUSES:
            self._finalizer.payment_refunded(tx, fully=True)
        elif status == "PARTIALLY_REFUNDED":
            self._finalizer.payment_refunded(tx, fully=False)
        else:
            logger.warning("PayPal webhook %s for capture %s, but PayPal reports it as %s: ignored.", event_type, capture_id, status)

    @staticmethod
    def _disputed_capture_ids(resource: Dict[str, Any]) -> List[str]:
        ids = []
        for item in resource.get("disputed_transactions") or []:
            if isinstance(item, dict) and item.get("seller_transaction_id"):
                ids.append(str(item["seller_transaction_id"]))
        return ids

    def _disputed(self, resource: Dict[str, Any]) -> None:
        """A chargeback: applied from the dispute as PayPal holds it now, never from the event snapshot.

        PayPal resends an event unchanged, possibly after the dispute was resolved: a stale copy must not put
        an order back on hold.
        """
        if not any(self._transactions.get_by_capture_id(cid) for cid in self._disputed_capture_ids(resource)):
            return  # not a dispute on a ZenShop session
        dispute_id = str(resource.get("dispute_id") or "")
        if not _DISPUTE_ID.fullmatch(dispute_id):
            logger.warning("PayPal dispute webhook without a valid dispute id: ignored.")
            return
        current = self._read("dispute", dispute_id, self._client.get_dispute)
        if str(current.get("status") or "").upper() in CLOSED_DISPUTE_STATUSES:
            logger.info("PayPal dispute %s is already %s: nothing to hold.", dispute_id, current.get("status"))
            return
        for capture_id in self._disputed_capture_ids(current):
            tx = self._transactions.get_by_capture_id(capture_id)
            if tx is not None:
                self._finalizer.payment_disputed(tx)
