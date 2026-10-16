"""FastAPI Router for PayPal plugin handling checkout order creation and capture in sandbox and production."""

import time
from typing import Dict, Any, Optional, List
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.controllers.settings import SettingsController
from app.controllers.order import OrderController
from app.routes.order import get_order_controller
from app.schemas.user import UserInternal
from app.schemas.order import CreateOrderPayload, CreateOrderItemPayload
from app.core.permissions import get_current_user
from app.plugins.paypal.service import PayPalClient, PayPalAPIError


router = APIRouter(prefix="/paypal", tags=["Plugin: PayPal"])


def get_paypal_client(db: Session = Depends(get_db)) -> PayPalClient:
    """Instantiate PayPalClient from stored plugin configuration in DB."""
    settings_ctrl = SettingsController(db=db)
    settings_orm = settings_ctrl.get_or_create_settings()
    extra = settings_orm.extra_settings or {}
    client_id = extra.get("paypal_client_id", "")
    secret_key = extra.get("paypal_secret_key", "")
    env = extra.get("paypal_environment", "sandbox")
    return PayPalClient(client_id=client_id, secret_key=secret_key, environment=env)


class PayPalConfigResponse(BaseModel):
    is_configured: bool
    client_id: str
    environment: str
    currency: str


class CreatePayPalOrderRequest(BaseModel):
    amount: float = Field(..., gt=0, description="Total order amount")
    currency: Optional[str] = "EUR"
    reference_id: Optional[str] = None
    is_pay_in_3: bool = Field(default=False, description="Flag indicating 3-installment payment option")
    return_url: Optional[str] = None
    cancel_url: Optional[str] = None


class CapturePayPalOrderRequest(BaseModel):
    paypal_order_id: str
    items: List[CreateOrderItemPayload]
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
    currency = store_cfg.get("store_currency", "EUR")

    return PayPalConfigResponse(
        is_configured=client.is_configured,
        client_id=client.client_id if client.is_configured else "",
        environment=client.environment,
        currency=currency,
    )


@router.post("/create-order", summary="Create order on PayPal REST API (Sandbox or Production)")
def create_paypal_order(
    payload: CreatePayPalOrderRequest,
    client: PayPalClient = Depends(get_paypal_client),
) -> Dict[str, Any]:
    """Create a PayPal v2 checkout order. Returns PayPal Order ID and approval URL."""
    if not client.is_configured:
        # Transparent simulation mode when API credentials are not yet entered
        sim_id = f"sim_order_{int(time.time() * 1000)}"
        return {
            "order_id": sim_id,
            "status": "CREATED",
            "is_simulated": True,
            "environment": client.environment,
            "is_pay_in_3": payload.is_pay_in_3,
        }

    try:
        order_data = client.create_order(
            amount=payload.amount,
            currency=payload.currency or "EUR",
            reference_id=payload.reference_id,
            return_url=payload.return_url,
            cancel_url=payload.cancel_url,
            is_pay_in_3=payload.is_pay_in_3,
        )
        approve_url = None
        for link in order_data.get("links", []):
            if link.get("rel") == "approve":
                approve_url = link.get("href")
                break

        return {
            "order_id": order_data.get("id"),
            "status": order_data.get("status", "CREATED"),
            "is_simulated": False,
            "environment": client.environment,
            "links": order_data.get("links", []),
            "approve_url": approve_url,
        }
    except PayPalAPIError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Errore PayPal durante la creazione dell'ordine: {str(exc)}",
        )


@router.post("/capture-order", summary="Capture approved PayPal payment and finalize ZenShop order")
def capture_paypal_order(
    payload: CapturePayPalOrderRequest,
    current_user: UserInternal = Depends(get_current_user),
    client: PayPalClient = Depends(get_paypal_client),
    order_ctrl: OrderController = Depends(get_order_controller),
) -> Dict[str, Any]:
    """Capture PayPal order and create confirmed customer order in ZenShop."""
    if not current_user or not current_user.id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Autenticazione richiesta per completare l'ordine.",
        )

    is_simulated = payload.paypal_order_id.startswith("sim_") or not client.is_configured
    capture_id = f"tx_{payload.paypal_order_id}"

    if not is_simulated:
        try:
            capture_data = client.capture_order(payload.paypal_order_id)
            capture_status = capture_data.get("status")

            # Extract capture transaction id
            units = capture_data.get("purchase_units", [])
            if units:
                payments = units[0].get("payments", {})
                captures = payments.get("captures", [])
                if captures:
                    capture_id = captures[0].get("id", capture_id)

            if capture_status not in ("COMPLETED", "APPROVED"):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Transazione PayPal non completata (stato: {capture_status}).",
                )
        except PayPalAPIError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Errore durante la cattura del pagamento PayPal: {str(exc)}",
            )

    # Finalize ZenShop Order in Database
    payment_method_label = "PayPal (3 rate)" if payload.is_pay_in_3 else "PayPal"
    notes = payload.customer_notes or ""
    if is_simulated:
        notes = f"[Simulazione] {notes}".strip()
    else:
        notes = f"[PayPal TxID: {capture_id} ({client.environment.upper()})] {notes}".strip()

    create_payload = CreateOrderPayload(
        items=payload.items,
        shipping_address=payload.shipping_address,
        shipping_city=payload.shipping_city,
        shipping_postal_code=payload.shipping_postal_code,
        shipping_name=payload.shipping_name,
        shipping_phone=payload.shipping_phone,
        shipping_email=payload.shipping_email,
        payment_method=payment_method_label,
        discount_codes=payload.discount_codes,
        customer_notes=notes,
    )

    try:
        new_order = order_ctrl.create_order(payload=create_payload, current_user=current_user)
        # Update status to processing once paid
        order_ctrl.update_status(order_id=new_order.id, new_status="processing", current_user=current_user)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Errore durante la registrazione dell'ordine a sistema: {str(exc)}",
        )

    return {
        "success": True,
        "order_number": new_order.order_number,
        "order_id": new_order.id,
        "transaction_id": capture_id,
        "payment_method": payment_method_label,
        "environment": client.environment if not is_simulated else "simulation",
        "is_simulated": is_simulated,
    }
