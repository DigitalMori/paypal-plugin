"""Reconciliation of PayPal captures against the server-side session snapshot (pure rules, SRP).

Shared by the browser capture flow and by webhooks, so both accept exactly the same captures:
only a COMPLETED capture whose amount and currency match the snapshot is valid.
"""

import logging
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Optional

from app.plugins.paypal.errors import PayPalCheckoutError

logger = logging.getLogger(__name__)

AMOUNT_TOLERANCE = 0.01


def capture_from_order(order_data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """First capture of a PayPal order payload (capture response, order details or order webhook)."""
    units = order_data.get("purchase_units") or []
    captures = (units[0].get("payments") or {}).get("captures") or [] if units else []
    return captures[0] if captures else None


def authorization_from_order(order_data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """First authorization of a PayPal order payload (authorize response or order details)."""
    units = order_data.get("purchase_units") or []
    authorizations = (units[0].get("payments") or {}).get("authorizations") or [] if units else []
    return authorizations[0] if authorizations else None


def _cents(value: Any) -> Optional[Decimal]:
    """``value`` as an exact two-decimal amount (the precision of every PayPal currency at most), or None if unreadable."""
    try:
        return Decimal(str(value)).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None


def verify_capture(capture: Optional[Dict[str, Any]], tx: Any) -> str:
    """Return the capture id when the capture settles the session snapshot; raise otherwise."""
    reference = getattr(tx, "paypal_order_id", "?")
    if not capture:
        logger.error("PayPal capture missing for order %s", reference)
        raise PayPalCheckoutError("Invalid response from the payment provider.")
    if capture.get("status") != "COMPLETED":
        logger.warning("PayPal capture status not COMPLETED for %s: %s", reference, capture.get("status"))
        raise PayPalCheckoutError("PayPal payment capture not completed.")

    amount_info = capture.get("amount") or {}
    captured_value = amount_info.get("value")
    captured_currency = (amount_info.get("currency_code") or "").upper()
    if _cents(captured_value) is None or _cents(captured_value) != _cents(tx.amount):
        logger.error("Amount mismatch for order %s: captured %s %s vs expected %s %s", reference, captured_value, captured_currency, tx.amount, tx.currency)
        raise PayPalCheckoutError("Amount reconciliation failed: the paid amount does not match the expected order.")
    if captured_currency != (tx.currency or "").upper():
        logger.error("Currency mismatch for order %s: captured %s vs expected %s", reference, captured_currency, tx.currency)
        raise PayPalCheckoutError("Currency reconciliation failed: the currency does not match the expected order.")

    capture_id = capture.get("id")
    if not capture_id:
        raise PayPalCheckoutError("Invalid response from the payment provider.")
    return capture_id


def verify_authorization(authorization: Optional[Dict[str, Any]], tx: Any) -> str:
    """Return the authorization id when the held amount settles the session snapshot; raise otherwise."""
    reference = getattr(tx, "paypal_order_id", "?")
    if not authorization:
        logger.error("PayPal authorization missing for order %s", reference)
        raise PayPalCheckoutError("Invalid response from the payment provider.")
    if authorization.get("status") != "CREATED":  # CREATED: approved and funds reserved
        logger.warning("PayPal authorization status not CREATED for %s: %s", reference, authorization.get("status"))
        raise PayPalCheckoutError("PayPal payment authorization not completed.")
    amount_info = authorization.get("amount") or {}
    value, currency = amount_info.get("value"), (amount_info.get("currency_code") or "").upper()
    if _cents(value) is None or _cents(value) != _cents(tx.amount):
        logger.error("Amount mismatch for order %s: authorized %s %s vs expected %s %s", reference, value, currency, tx.amount, tx.currency)
        raise PayPalCheckoutError("Amount reconciliation failed: the paid amount does not match the expected order.")
    if currency != (tx.currency or "").upper():
        logger.error("Currency mismatch for order %s: authorized %s vs expected %s", reference, currency, tx.currency)
        raise PayPalCheckoutError("Currency reconciliation failed: the currency does not match the expected order.")
    if not authorization.get("id"):
        raise PayPalCheckoutError("Invalid response from the payment provider.")
    return authorization["id"]


def is_already_authorized_error(exc: Any) -> bool:
    """PayPal answered that the order was authorized before (e.g. a lost response or a retry)."""
    details = getattr(exc, "details", None) or {}
    issues = [d.get("issue") for d in details.get("details", []) if isinstance(d, dict)]
    return getattr(exc, "status_code", None) == 422 and "ORDER_ALREADY_AUTHORIZED" in issues


def is_already_captured_error(exc: Any) -> bool:
    """PayPal answered that the order was captured before (e.g. a lost response or a retry)."""
    details = getattr(exc, "details", None) or {}
    issues = [d.get("issue") for d in details.get("details", []) if isinstance(d, dict)]
    return getattr(exc, "status_code", None) == 422 and "ORDER_ALREADY_CAPTURED" in issues
