"""FastAPI Router for PayPal plugin handling checkout order creation, server reconciliation, capture, and webhooks."""

import time
from datetime import timezone
from typing import Dict, Any, Optional, List
from fastapi import APIRouter, Depends, HTTPException, Request, Header, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.db.models import (
    ProductORM,
    ProductVariantORM,
    DiscountCodeORM,
    OrderORM,
)
from app.plugins.paypal.models import PayPalTransactionORM
from app.controllers.settings import SettingsController
from app.controllers.order import OrderController
from app.routes.order import get_order_controller
from app.schemas.user import UserInternal
from app.schemas.order import CreateOrderPayload, CreateOrderItemPayload
from app.core.permissions import get_current_user
from app.core.config import settings
from app.core.utils import utc_now
from app.services.shipping import ShippingCalculationRequest
from app.services.size_pricing import resolve_size_row
from app.core.exceptions import BusinessRuleViolationError
import logging
from app.plugins.paypal.service import PayPalClient, PayPalAPIError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/paypal", tags=["Plugin: PayPal"])


def get_paypal_client(db: Session = Depends(get_db)) -> PayPalClient:
    """Instantiate PayPalClient from stored plugin configuration in DB."""
    settings_ctrl = SettingsController(db=db)
    settings_orm = settings_ctrl.get_or_create_settings()
    extra = settings_orm.extra_settings or {}
    client_id = extra.get("paypal_client_id", "")
    from app.core.security import decrypt_field
    secret_key = decrypt_field(extra.get("paypal_secret_key", "")) or ""
    env = extra.get("paypal_environment", "sandbox")
    webhook_id = extra.get("paypal_webhook_id", "") or getattr(settings, "PAYPAL_WEBHOOK_ID", "") or ""
    return PayPalClient(
        client_id=client_id,
        secret_key=secret_key,
        environment=env,
        webhook_id=webhook_id,
    )


def get_optional_current_user(
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db),
) -> Optional[UserInternal]:
    """Dependency helper to optionally resolve the current user if authorization is present."""
    if not authorization:
        return None
    try:
        return get_current_user(authorization=authorization, db=db)
    except HTTPException:
        return None


class PayPalConfigResponse(BaseModel):
    is_configured: bool
    client_id: str
    environment: str
    currency: str


class CreatePayPalOrderRequest(BaseModel):
    items: Optional[List[CreateOrderItemPayload]] = None
    amount: Optional[float] = Field(default=None, description="Client amount hint (overridden by server calculation if items provided)")
    currency: Optional[str] = "EUR"
    reference_id: Optional[str] = None
    shipping_address: Optional[str] = None
    shipping_city: Optional[str] = None
    shipping_postal_code: Optional[str] = None
    shipping_name: Optional[str] = None
    shipping_phone: Optional[str] = None
    shipping_email: Optional[str] = None
    discount_codes: Optional[List[str]] = None
    customer_notes: Optional[str] = None
    is_pay_in_3: bool = Field(default=False, description="Flag indicating 3-installment payment option")
    return_url: Optional[str] = None
    cancel_url: Optional[str] = None


class CapturePayPalOrderRequest(BaseModel):
    paypal_order_id: str
    items: Optional[List[CreateOrderItemPayload]] = None
    shipping_address: Optional[str] = None
    shipping_city: Optional[str] = None
    shipping_postal_code: Optional[str] = None
    shipping_name: Optional[str] = None
    shipping_phone: Optional[str] = None
    shipping_email: Optional[str] = None
    discount_codes: Optional[List[str]] = None
    customer_notes: Optional[str] = None
    is_pay_in_3: bool = False


@router.get("/config", response_model=PayPalConfigResponse, summary="Get public PayPal SDK configuration")
def get_paypal_config(
    db: Session = Depends(get_db),
    client: PayPalClient = Depends(get_paypal_client),
) -> PayPalConfigResponse:
    """Return public client-side configuration for PayPal SDK (client_id, environment, currency)."""
    settings_ctrl = SettingsController(db=db)
    store_cfg = settings_ctrl.get_store_settings()
    currency = store_cfg.get("currency") or store_cfg.get("store_currency", "EUR")

    return PayPalConfigResponse(
        is_configured=client.is_configured,
        client_id=client.client_id if client.is_configured else "",
        environment=client.environment,
        currency=currency,
    )


def _same_origin_url(request: Request, candidate: Optional[str], default_path: str) -> str:
    """Rebuild a client-supplied redirect URL on the trusted store origin (prevents open redirects).

    Only the path and query of the candidate are kept; scheme and host always come from the
    validated store base URL.
    """
    from urllib.parse import urlsplit
    from app.core.security import get_safe_base_url

    base = get_safe_base_url(request).rstrip("/")
    path = default_path
    if candidate and isinstance(candidate, str):
        parts = urlsplit(candidate.strip())
        if parts.path.startswith("/") and not parts.path.startswith("//"):
            path = parts.path + (f"?{parts.query}" if parts.query else "")
    return f"{base}{path}"


@router.post("/create-order", summary="Create order on PayPal REST API (Sandbox or Production)")
def create_paypal_order(
    request: Request,
    payload: CreatePayPalOrderRequest,
    client: PayPalClient = Depends(get_paypal_client),
    db: Session = Depends(get_db),
    current_user: Optional[UserInternal] = Depends(get_optional_current_user),
) -> Dict[str, Any]:
    """Create a PayPal v2 checkout order with authoritative server-side calculation and immutable session."""
    settings_ctrl = SettingsController(db=db)
    store_cfg = settings_ctrl.get_store_settings()
    configured_currency = (store_cfg.get("currency") or store_cfg.get("store_currency") or "EUR").upper()
    # SECURITY: the currency is always the store's configured one; the client-supplied
    # `payload.currency` is ignored (otherwise 100 JPY could pay for 100 EUR).
    currency = configured_currency

    validated_items: List[Dict[str, Any]] = []
    authoritative_amount: float = 0.0

    if payload.items and len(payload.items) > 0:
        subtotal = 0.0
        total_weight = 0.0
        total_volume = 0.0

        for item in payload.items:
            prod = db.query(ProductORM).filter(ProductORM.id == item.product_id).first()
            if not prod:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Product with ID {item.product_id} not found.",
                )
            if not prod.is_active:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Product '{prod.name}' is not available for purchase.",
                )
            if prod.stock is not None and item.quantity > prod.stock:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Requested quantity for '{prod.name}' is not available (available: {prod.stock}).",
                )

            unit_p = float(prod.price)
            variant_obj = None
            size_res = None

            if item.variant_id:
                variant_obj = db.query(ProductVariantORM).filter(ProductVariantORM.id == item.variant_id).first()
                if variant_obj:
                    try:
                        size_res = resolve_size_row(db, variant_obj.id, getattr(item, "size_value", None))
                    except BusinessRuleViolationError as exc:
                        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=exc.detail)
                    if size_res is not None:
                        if size_res.stock is not None and item.quantity > size_res.stock:
                            raise HTTPException(
                                status_code=status.HTTP_400_BAD_REQUEST,
                                detail=f"Requested quantity for size '{size_res.value}' is not available.",
                            )
                    elif variant_obj.stock is not None and item.quantity > variant_obj.stock:
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"Requested quantity for variant '{variant_obj.name}' is not available.",
                        )
                    if variant_obj.price is not None:
                        unit_p = float(variant_obj.price)
                    if size_res is not None and size_res.price is not None:
                        unit_p = size_res.price

            it_total = unit_p * item.quantity
            subtotal += it_total

            w = variant_obj.weight if (variant_obj and variant_obj.weight is not None) else (getattr(prod, "weight", 0.0) or 0.0)
            v = variant_obj.volume if (variant_obj and variant_obj.volume is not None) else (getattr(prod, "volume", 0.0) or 0.0)
            if size_res is not None:
                if size_res.weight is not None:
                    w = size_res.weight
                if size_res.volume is not None:
                    v = size_res.volume
            total_weight += w * item.quantity
            total_volume += v * item.quantity

            validated_items.append({
                "product_id": prod.id,
                "product_name": prod.name,
                "quantity": item.quantity,
                "variant_id": variant_obj.id if variant_obj else item.variant_id,
                "variant_name": item.variant_name if item.variant_name else (variant_obj.name if variant_obj else None),
                "size_value": size_res.value if size_res else None,
                "unit_price": unit_p,
                "total_price": it_total,
            })

        # Calculate discounts strictly server-side
        discount_amount = 0.0
        if payload.discount_codes:
            raw_codes = [c.strip().upper() for c in payload.discount_codes if c and c.strip()]
            if raw_codes:
                now_utc = utc_now()
                valid_dcs = []
                for code in raw_codes:
                    dc = db.query(DiscountCodeORM).filter(DiscountCodeORM.code == code).first()
                    if dc and dc.is_active:
                        exp = dc.expires_at if (dc.expires_at and dc.expires_at.tzinfo) else (dc.expires_at.replace(tzinfo=timezone.utc) if dc.expires_at else None)
                        if not exp or exp >= now_utc:
                            valid_dcs.append(dc)

                percentages = [dc for dc in valid_dcs if dc.discount_type == "percentage"]
                fixed_total = min(sum(float(dc.value) for dc in valid_dcs if dc.discount_type == "fixed"), subtotal)
                percentage_amount = (subtotal - fixed_total) * float(percentages[0].value) / 100.0 if percentages else 0.0
                discount_amount = round(min(fixed_total + percentage_amount, subtotal), 2)

        # Calculate shipping strictly server-side
        shipping_res = settings_ctrl.calculate_shipping_cost(
            ShippingCalculationRequest(
                weight=total_weight,
                volume=total_volume,
                subtotal=max(0.0, subtotal - discount_amount),
            )
        )
        shipping_fee = float(shipping_res.shipping_cost)

        authoritative_amount = max(0.01, round(subtotal - discount_amount + shipping_fee, 2))
    else:
        # SECURITY: never accept a client-chosen amount. The charged amount must always be
        # computed server-side from the cart items, which are then snapshotted on the transaction.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The cart is empty: specify the order items.",
        )

    # Order creation with PayPal API or controlled local simulation
    is_simulated = False
    if not client.is_configured:
        if not settings.DEBUG:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="PayPal is not configured in the current environment.",
            )
        sim_id = f"sim_order_{int(time.time() * 1000)}"
        order_id = sim_id
        is_simulated = True
        approve_url = None
        order_status = "CREATED"
        links = []
    else:
        try:
            order_data = client.create_order(
                amount=authoritative_amount,
                currency=currency,
                reference_id=payload.reference_id,
                return_url=_same_origin_url(request, payload.return_url, "/checkout?paypal_return=1"),
                cancel_url=_same_origin_url(request, payload.cancel_url, "/checkout"),
                is_pay_in_3=payload.is_pay_in_3,
            )
            order_id = order_data.get("id")
            order_status = order_data.get("status", "CREATED")
            links = order_data.get("links", [])
            approve_url = None
            for link in links:
                if link.get("rel") == "approve":
                    approve_url = link.get("href")
                    break
        except PayPalAPIError as exc:
            logger.error("PayPal order creation failed: %s (status: %s, details: %s)", exc, getattr(exc, "status_code", None), getattr(exc, "details", None))
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Unable to start the PayPal payment. Please try again later.",
            )

    # Persist immutable transaction session server-side
    tx = PayPalTransactionORM(
        paypal_order_id=order_id,
        user_id=current_user.id if current_user else None,
        amount=authoritative_amount,
        currency=currency,
        status="CREATED",
        cart_items=validated_items,
        shipping_info={
            "shipping_address": payload.shipping_address,
            "shipping_city": payload.shipping_city,
            "shipping_postal_code": payload.shipping_postal_code,
            "shipping_name": payload.shipping_name,
            "shipping_phone": payload.shipping_phone,
            "shipping_email": payload.shipping_email,
        },
        discount_codes=payload.discount_codes or [],
        customer_notes=payload.customer_notes,
        is_pay_in_3=payload.is_pay_in_3,
    )
    db.add(tx)
    db.commit()

    return {
        "order_id": order_id,
        "amount": authoritative_amount,
        "currency": currency,
        "status": order_status,
        "is_simulated": is_simulated,
        "environment": client.environment if not is_simulated else "simulation",
        "links": links,
        "approve_url": approve_url,
        "is_pay_in_3": payload.is_pay_in_3,
    }


@router.post("/capture-order", summary="Capture approved PayPal payment and finalize ZenShop order")
def capture_paypal_order(
    payload: CapturePayPalOrderRequest,
    current_user: UserInternal = Depends(get_current_user),
    client: PayPalClient = Depends(get_paypal_client),
    db: Session = Depends(get_db),
    order_ctrl: OrderController = Depends(get_order_controller),
) -> Dict[str, Any]:
    """Capture PayPal order, reconcile server-side transaction, and create confirmed customer order."""
    if not current_user or not current_user.id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required to complete the order.",
        )

    # 1. Reconcile with immutable server-side PayPal transaction
    tx = db.query(PayPalTransactionORM).filter(
        PayPalTransactionORM.paypal_order_id == payload.paypal_order_id
    ).first()

    if not tx:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="PayPal transaction not found or not linked to any valid checkout session.",
        )

    # 2. Strict User Authorization check
    if tx.user_id is not None and tx.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Unauthorized access: the PayPal session belongs to another user.",
        )
    if tx.user_id is None:
        tx.user_id = current_user.id

    # 3. Idempotency Check: if already completed and linked to an order, return it immediately
    if tx.status == "COMPLETED" and tx.order_id:
        existing_order = db.query(OrderORM).filter(OrderORM.id == tx.order_id).first()
        if existing_order:
            return {
                "success": True,
                "order_number": existing_order.order_number,
                "order_id": existing_order.id,
                "transaction_id": tx.capture_id or f"tx_{tx.paypal_order_id}",
                "payment_method": existing_order.payment_method,
                "environment": client.environment if client.is_configured else "simulation",
                "is_simulated": not client.is_configured,
                "idempotent": True,
            }

    # 4. Strictly evaluate simulation: sim_ strings NEVER bypass capture when PayPal is configured
    is_simulated = (not client.is_configured) and settings.DEBUG and payload.paypal_order_id.startswith("sim_")
    capture_id = f"tx_{payload.paypal_order_id}"

    if not is_simulated:
        try:
            capture_data = client.capture_order(payload.paypal_order_id)
        except PayPalAPIError as exc:
            logger.error("PayPal capture failed for order %s: %s (status: %s, details: %s)", payload.paypal_order_id, exc, getattr(exc, "status_code", None), getattr(exc, "details", None))
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Unable to complete the PayPal payment. Check your account status or try again.",
            )

        capture_status = capture_data.get("status")

        # ONLY COMPLETED is acceptable. APPROVED is explicitly rejected!
        if capture_status != "COMPLETED":
            logger.warning("PayPal capture status not COMPLETED for %s: %s", payload.paypal_order_id, capture_status)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"PayPal transaction not completed (status: {capture_status}). Only the COMPLETED status is considered valid.",
            )

        # Extract capture transaction id, amount, and currency
        units = capture_data.get("purchase_units", [])
        if not units:
            logger.error("PayPal response missing purchase_units for order %s: %s", payload.paypal_order_id, capture_data)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid response from the payment provider.",
            )

        payments = units[0].get("payments", {})
        captures = payments.get("captures", [])
        if not captures:
            logger.error("PayPal response missing captures for order %s: %s", payload.paypal_order_id, capture_data)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid response from the payment provider.",
            )

        first_capture = captures[0]
        if first_capture.get("status") != "COMPLETED":
            logger.warning("PayPal first capture status not COMPLETED for %s: %s", payload.paypal_order_id, first_capture.get("status"))
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="PayPal payment capture not completed.",
            )

        capture_id = first_capture.get("id", capture_id)
        amount_info = first_capture.get("amount", {})
        captured_val = float(amount_info.get("value", 0.0))
        captured_curr = (amount_info.get("currency_code") or "").upper()

        # Reconcile captured amount and currency against immutable server record
        if abs(captured_val - float(tx.amount)) > 0.01:
            logger.error("Amount mismatch for order %s: captured %s %s vs expected %s %s", payload.paypal_order_id, captured_val, captured_curr, tx.amount, tx.currency)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Amount reconciliation failed: the paid amount does not match the expected order.",
            )
        if captured_curr != tx.currency.upper():
            logger.error("Currency mismatch for order %s: captured %s vs expected %s", payload.paypal_order_id, captured_curr, tx.currency)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Currency reconciliation failed: the currency does not match the expected order.",
            )
    else:
        capture_id = f"sim_tx_{payload.paypal_order_id}"

    # 5. Build order items from immutable server snapshot (prevent client cart substitution)
    if tx.cart_items and len(tx.cart_items) > 0:
        final_items = [
            CreateOrderItemPayload(
                product_id=it["product_id"],
                quantity=it["quantity"],
                variant_id=it.get("variant_id"),
                variant_name=it.get("variant_name"),
                size_value=it.get("size_value"),
            )
            for it in tx.cart_items
        ]
    else:
        # SECURITY: order items come exclusively from the server-side snapshot taken when the
        # PayPal order was created; client-supplied items are ignored to prevent cart substitution.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No items linked to the PayPal transaction.",
        )

    ship_info = tx.shipping_info or {}
    payment_method_label = "PayPal (3 rate)" if (tx.is_pay_in_3 or payload.is_pay_in_3) else "PayPal"
    notes = tx.customer_notes or payload.customer_notes or ""
    if is_simulated:
        notes = f"[Simulation] {notes}".strip()
    else:
        notes = f"[PayPal TxID: {capture_id} ({client.environment.upper()})] {notes}".strip()

    create_payload = CreateOrderPayload(
        items=final_items,
        shipping_address=ship_info.get("shipping_address") or payload.shipping_address,
        shipping_city=ship_info.get("shipping_city") or payload.shipping_city,
        shipping_postal_code=ship_info.get("shipping_postal_code") or payload.shipping_postal_code,
        shipping_name=ship_info.get("shipping_name") or payload.shipping_name,
        shipping_phone=ship_info.get("shipping_phone") or payload.shipping_phone,
        shipping_email=ship_info.get("shipping_email") or payload.shipping_email,
        payment_method=payment_method_label,
        payment_reference=capture_id,
        discount_codes=tx.discount_codes or payload.discount_codes,
        customer_notes=notes,
    )

    try:
        new_order = order_ctrl.create_order(payload=create_payload, current_user=current_user, trusted_payment=True)
        # SECURITY: only mark the order as paid/processing when the order total matches the amount
        # actually captured. A mismatch (e.g. prices changed between creation and capture) leaves the
        # order pending for manual review instead of shipping goods that were not fully paid.
        order_total = float(getattr(new_order, "total_amount", 0.0) or 0.0)
        if abs(order_total - float(tx.amount)) <= 0.01:
            order_ctrl.update_status(order_id=new_order.id, new_status="processing", current_user=current_user)
        else:
            logger.error(
                "PayPal order %s: captured %s %s but order %s totals %s. Order left pending for manual review.",
                payload.paypal_order_id, tx.amount, tx.currency, new_order.order_number, order_total,
            )
    except Exception as exc:
        logger.error("Internal order registration failed after PayPal capture %s: %s", capture_id, exc, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="An error occurred while recording the order.",
        )

    # 6. Update transaction state for future idempotency
    tx.status = "COMPLETED"
    tx.capture_id = capture_id
    tx.order_id = new_order.id
    db.commit()

    return {
        "success": True,
        "order_number": new_order.order_number,
        "order_id": new_order.id,
        "transaction_id": capture_id,
        "payment_method": payment_method_label,
        "environment": client.environment if not is_simulated else "simulation",
        "is_simulated": is_simulated,
    }


@router.post("/webhook", summary="Receive and verify signed PayPal webhook notifications")
async def handle_paypal_webhook(
    request: Request,
    db: Session = Depends(get_db),
    client: PayPalClient = Depends(get_paypal_client),
) -> Dict[str, Any]:
    """Verify cryptographically signed PayPal webhooks and idempotently update transaction state."""
    try:
        body_json = await request.json()
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The webhook payload is not valid JSON.",
        )

    headers = request.headers
    transmission_id = headers.get("PAYPAL-TRANSMISSION-ID") or headers.get("paypal-transmission-id")
    transmission_time = headers.get("PAYPAL-TRANSMISSION-TIME") or headers.get("paypal-transmission-time")
    cert_url = headers.get("PAYPAL-CERT-URL") or headers.get("paypal-cert-url")
    auth_algo = headers.get("PAYPAL-AUTH-ALGO") or headers.get("paypal-auth-algo")
    transmission_sig = headers.get("PAYPAL-TRANSMISSION-SIG") or headers.get("paypal-transmission-sig")
    # Resolve dynamically configured PayPal Webhook ID from client/backoffice or settings
    webhook_id = (
        client.webhook_id
        or getattr(settings, "PAYPAL_WEBHOOK_ID", "")
        or ""
    ).strip()

    if not webhook_id:
        if client._is_test_env():
            webhook_id = "zenshop_paypal_webhook"
        else:
            logger.error("PayPal Webhook ID not configured. Unable to verify the webhook signature.")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="PayPal Webhook ID is not configured in the backoffice.",
            )

    if not transmission_sig:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing PayPal webhook cryptographic signature.",
        )

    is_valid = client.verify_webhook_signature(
        transmission_id=transmission_id or "",
        transmission_time=transmission_time or "",
        cert_url=cert_url or "",
        auth_algo=auth_algo or "",
        transmission_sig=transmission_sig,
        webhook_id=webhook_id,
        webhook_event=body_json,
    )

    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid PayPal webhook signature.",
        )

    event_type = body_json.get("event_type", "")
    resource = body_json.get("resource", {})

    if event_type in ("PAYMENT.CAPTURE.COMPLETED", "CHECKOUT.ORDER.COMPLETED"):
        order_ref = resource.get("id") or resource.get("order_id")
        if order_ref:
            tx = db.query(PayPalTransactionORM).filter(
                (PayPalTransactionORM.paypal_order_id == order_ref) | (PayPalTransactionORM.capture_id == order_ref)
            ).first()
            if tx and tx.status != "COMPLETED":
                tx.status = "COMPLETED"
                db.commit()

    return {"status": "success", "event_type": event_type}
