"""FastAPI Router for the PayPal plugin: HTTP adapter over the checkout and webhook services."""

import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.controllers.order import OrderController
from app.core.config import settings
from app.core.permissions import get_current_user
from app.core.rate_limit import checkout_limiter
from app.db.session import get_db
from app.plugins.paypal.checkout import PayPalCheckoutService
from app.plugins.paypal.repository import PayPalTransactionRepository
from app.plugins.paypal.schemas import (  # noqa: F401 (re-exported for existing importers)
    CapturePayPalOrderRequest,
    CreatePayPalOrderRequest,
    PayPalConfigResponse,
)
from app.plugins.paypal.service import PayPalClient, paypal_client_from_settings
from app.plugins.paypal.webhooks import PayPalWebhookHandler
from app.repositories.order import OrderRepository
from app.routes.order import get_order_controller
from app.schemas.user import UserInternal
from app.services.checkout import CheckoutQuoteService
from app.services.store_settings import IStoreSettingsProvider, get_store_settings_provider

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/paypal", tags=["Plugin: PayPal"])


def get_paypal_client(
    store: IStoreSettingsProvider = Depends(get_store_settings_provider),
) -> PayPalClient:
    """Instantiate PayPalClient from stored plugin configuration in DB."""
    return paypal_client_from_settings(
        store.get_or_create_settings(),
        default_webhook_id=getattr(settings, "PAYPAL_WEBHOOK_ID", "") or "",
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


def get_paypal_checkout_service(
    client: PayPalClient = Depends(get_paypal_client),
    store: IStoreSettingsProvider = Depends(get_store_settings_provider),
    db: Session = Depends(get_db),
    order_ctrl: OrderController = Depends(get_order_controller),
) -> PayPalCheckoutService:
    """Compose the PayPal checkout use cases for the current request."""
    return PayPalCheckoutService(
        client=client,
        transactions=PayPalTransactionRepository(db),
        quoter=CheckoutQuoteService.for_session(db, store),
        orders=order_ctrl,
        order_lookup=OrderRepository(db).get,
        currency=store.get_or_create_settings().currency or "EUR",
        allow_simulation=bool(settings.DEBUG),
    )


def get_paypal_webhook_handler(
    client: PayPalClient = Depends(get_paypal_client),
    db: Session = Depends(get_db),
) -> PayPalWebhookHandler:
    return PayPalWebhookHandler(
        client=client,
        transactions=PayPalTransactionRepository(db),
        default_webhook_id=getattr(settings, "PAYPAL_WEBHOOK_ID", "") or "",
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
    current_user: Optional[UserInternal] = Depends(get_optional_current_user),
) -> Dict[str, Any]:
    """Create a PayPal v2 checkout order with authoritative server-side calculation and immutable session."""
    return checkout.create_order(
        payload,
        user_id=current_user.id if current_user else None,
        return_url=_same_origin_url(request, payload.return_url, "/checkout?paypal_return=1"),
        cancel_url=_same_origin_url(request, payload.cancel_url, "/checkout"),
    )


@router.post("/capture-order", summary="Capture approved PayPal payment and finalize ZenShop order")
def capture_paypal_order(
    payload: CapturePayPalOrderRequest,
    current_user: UserInternal = Depends(get_current_user),
    checkout: PayPalCheckoutService = Depends(get_paypal_checkout_service),
) -> Dict[str, Any]:
    """Capture PayPal order, reconcile server-side transaction, and create confirmed customer order."""
    return checkout.capture_order(payload, current_user)


@router.post("/webhook", summary="Receive and verify signed PayPal webhook notifications")
async def handle_paypal_webhook(
    request: Request,
    handler: PayPalWebhookHandler = Depends(get_paypal_webhook_handler),
) -> Dict[str, Any]:
    """Verify cryptographically signed PayPal webhooks and idempotently update transaction state."""
    try:
        body_json = await request.json()
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The webhook payload is not valid JSON.",
        )
    return handler.handle(body_json, request.headers)
