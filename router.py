"""FastAPI Router for the PayPal plugin: HTTP adapter over the checkout and webhook services."""

import json
import logging
import threading
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.permissions import get_storefront_user
from app.core.rate_limit import InMemoryRateLimiter, checkout_limiter
from app.db.session import get_db
from app.plugins.paypal.captures import capture_on_shipment_enabled
from app.plugins.paypal.checkout import PayPalCheckoutService
from app.plugins.paypal.finalizer import IOrderPlacement, PayPalOrderFinalizer
from app.plugins.paypal.repository import PayPalTransactionRepository
from app.plugins.paypal.schemas import (  # noqa: F401 (re-exported for existing importers)
    CapturePayPalOrderRequest,
    CreatePayPalOrderRequest,
    PayPalConfigResponse,
)
from app.plugins.paypal.env import default_webhook_id, simulation_allowed
from app.plugins.paypal.service import PayPalClient, paypal_client_from_settings
from app.plugins.paypal.webhooks import PayPalWebhookHandler, has_transmission_headers
from app.repositories.user import UserRepository
from app.routes.order import get_order_controller
from app.schemas.user import UserInternal
from app.core.collaborators import checkout_quote_service_for, order_repository_for
from app.plugins.paypal.service import PAYPAL_CURRENCIES
from app.services.purchasing import IPurchasingPolicy, get_purchasing_policy
from app.services.store_settings import IStoreSettingsProvider, get_store_settings_provider
from app.services.user_mapper import UserMapperService
from app.services.auth.email_verification import ensure_email_verified

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/paypal", tags=["Plugin: PayPal"])


def get_paypal_client(
    store: IStoreSettingsProvider = Depends(get_store_settings_provider),
) -> PayPalClient:
    """Instantiate PayPalClient from stored plugin configuration in DB."""
    return paypal_client_from_settings(
        store.get_or_create_settings(),
        default_webhook_id=default_webhook_id(),
    )


@router.get("/config", response_model=PayPalConfigResponse, summary="Get public PayPal SDK configuration")
def get_paypal_config(
    store: IStoreSettingsProvider = Depends(get_store_settings_provider),
    client: PayPalClient = Depends(get_paypal_client),
) -> PayPalConfigResponse:
    """Return public client-side configuration for PayPal SDK (client_id, environment, currency)."""
    currency = store.get_or_create_settings().currency or "EUR"

    return PayPalConfigResponse(
        is_configured=client.is_configured,
        client_id=client.client_id if client.is_configured else "",
        environment=client.environment,
        currency=currency,
        supported_currencies=sorted(PAYPAL_CURRENCIES),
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


def get_paypal_order_finalizer(
    client: PayPalClient = Depends(get_paypal_client),
    db: Session = Depends(get_db),
    order_ctrl: IOrderPlacement = Depends(get_order_controller),
) -> PayPalOrderFinalizer:
    """The single path that turns a captured PayPal session into an order (capture and webhook)."""
    orders = order_repository_for(db)
    return PayPalOrderFinalizer(
        transactions=PayPalTransactionRepository(db),
        orders=order_ctrl,
        order_lookup=orders.get,
        order_by_payment_reference=orders.find_by_payment_reference,
        environment=client.environment,
        refund_capture=lambda capture_id: client.refund_capture(capture_id, request_id=f"auto_refund_{capture_id}"),
        allow_simulation=simulation_allowed(settings),
    )


def get_paypal_checkout_service(
    client: PayPalClient = Depends(get_paypal_client),
    store: IStoreSettingsProvider = Depends(get_store_settings_provider),
    db: Session = Depends(get_db),
    finalizer: PayPalOrderFinalizer = Depends(get_paypal_order_finalizer),
) -> PayPalCheckoutService:
    """Compose the PayPal checkout use cases for the current request."""
    store_settings = store.get_or_create_settings()
    return PayPalCheckoutService(
        client=client,
        transactions=PayPalTransactionRepository(db),
        quoter=checkout_quote_service_for(db, store),
        finalizer=finalizer,
        currency=store_settings.currency or "EUR",
        allow_simulation=simulation_allowed(settings),
        store_name=getattr(store_settings, "store_name", None) or "ZenShop",
        capture_on_shipment=capture_on_shipment_enabled(getattr(store_settings, "extra_settings", None)),
    )


def get_paypal_webhook_handler(
    client: PayPalClient = Depends(get_paypal_client),
    db: Session = Depends(get_db),
    finalizer: PayPalOrderFinalizer = Depends(get_paypal_order_finalizer),
) -> PayPalWebhookHandler:
    users = UserRepository(db)

    def load_user(user_id: int) -> Optional[UserInternal]:
        user = users.get(user_id)
        return UserMapperService.orm_to_internal(user) if user else None

    return PayPalWebhookHandler(
        client=client,
        transactions=PayPalTransactionRepository(db),
        finalizer=finalizer,
        user_loader=load_user,
        default_webhook_id=default_webhook_id(),
    )


@router.post(
    "/create-order",
    summary="Create order on PayPal REST API (Sandbox or Production)",
    dependencies=[Depends(checkout_limiter)],
)
def create_paypal_order(
    request: Request,
    payload: CreatePayPalOrderRequest,
    checkout: PayPalCheckoutService = Depends(get_paypal_checkout_service),
    current_user: UserInternal = Depends(get_storefront_user),
    purchasing_policy: IPurchasingPolicy = Depends(get_purchasing_policy),
) -> Dict[str, Any]:
    """Create a PayPal v2 checkout order with authoritative server-side calculation and immutable session.

    SECURITY: the standard ``get_current_user`` dependency resolves the session from the
    Authorization header *or* the HttpOnly session cookies, and the session is bound to that user.
    """
    purchasing_policy.assert_purchases_enabled()
    ensure_email_verified(current_user)  # before the payment: the order itself would be refused after capture
    return checkout.create_order(
        payload,
        user_id=current_user.id,
        return_url=_same_origin_url(request, payload.return_url, "/checkout?paypal_return=1"),
        cancel_url=_same_origin_url(request, payload.cancel_url, "/checkout"),
    )


@router.post(
    "/capture-order",
    summary="Capture approved PayPal payment and finalize ZenShop order",
    dependencies=[Depends(checkout_limiter)],
)
def capture_paypal_order(
    payload: CapturePayPalOrderRequest,
    current_user: UserInternal = Depends(get_storefront_user),
    checkout: PayPalCheckoutService = Depends(get_paypal_checkout_service),
    purchasing_policy: IPurchasingPolicy = Depends(get_purchasing_policy),
) -> Dict[str, Any]:
    """Capture PayPal order, reconcile server-side transaction, and create confirmed customer order."""
    purchasing_policy.assert_purchases_enabled()
    ensure_email_verified(current_user)  # before the capture: money is never taken for an order that would be refused
    return checkout.capture_order(payload, current_user)


MAX_WEBHOOK_BODY_BYTES = 1024 * 1024  # 1 MB
paypal_webhook_limiter = InMemoryRateLimiter(requests_limit=120, window_seconds=60, name="paypal_webhook")
# Each verification holds a worker thread for a PayPal API round trip, and the transmission headers are
# easy to forge: across many IPs the per-IP limit alone would let them fill the shared threadpool. Past
# this many verifications at once the webhook answers 503 at once and PayPal delivers the event again.
MAX_CONCURRENT_WEBHOOK_VERIFICATIONS = 4
_webhook_slots = threading.BoundedSemaphore(MAX_CONCURRENT_WEBHOOK_VERIFICATIONS)


@router.post(
    "/webhook",
    summary="Receive and verify signed PayPal webhook notifications",
    dependencies=[Depends(paypal_webhook_limiter)],
)
async def handle_paypal_webhook(
    request: Request,
    handler: PayPalWebhookHandler = Depends(get_paypal_webhook_handler),
) -> Dict[str, Any]:
    """Verify cryptographically signed PayPal webhooks and idempotently update transaction state."""
    content_length = request.headers.get("content-length")
    if content_length and content_length.isdigit() and int(content_length) > MAX_WEBHOOK_BODY_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="Webhook payload exceeds maximum allowed size.",
        )
    # Unsigned requests are refused before any call to PayPal: verifying costs two PayPal API round trips.
    if not has_transmission_headers(request.headers):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Missing PayPal webhook transmission headers.")
    chunks = bytearray()
    async for chunk in request.stream():
        chunks.extend(chunk)
        if len(chunks) > MAX_WEBHOOK_BODY_BYTES:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail="Webhook payload exceeds maximum allowed size.",
            )
    try:
        body_json = json.loads(bytes(chunks))
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The webhook payload is not valid JSON.",
        )
    if not isinstance(body_json, dict):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="The webhook payload must be a JSON object.")
    if not _webhook_slots.acquire(blocking=False):
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Webhook processing busy; please retry.")
    try:
        # The handler makes blocking PayPal API and DB calls: keep them off the event loop.
        result = await run_in_threadpool(handler.handle, body_json, dict(request.headers))
    finally:
        _webhook_slots.release()
    if result.get("status") == "retry":
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Webhook processing deferred; please retry.")
    return result
