"""Request/response models of the PayPal plugin API."""

from typing import List, Optional

from pydantic import BaseModel, Field

from app.schemas.order import CreateOrderItemPayload


class PayPalConfigResponse(BaseModel):
    is_configured: bool
    client_id: str
    environment: str
    currency: str


class PayPalShippingInfo(BaseModel):
    shipping_address: Optional[str] = None
    shipping_city: Optional[str] = None
    shipping_postal_code: Optional[str] = None
    shipping_name: Optional[str] = None
    shipping_phone: Optional[str] = None
    shipping_email: Optional[str] = None


class CreatePayPalOrderRequest(PayPalShippingInfo):
    items: Optional[List[CreateOrderItemPayload]] = None
    amount: Optional[float] = Field(default=None, description="Client amount hint (overridden by server calculation if items provided)")
    currency: Optional[str] = "EUR"
    reference_id: Optional[str] = None
    discount_codes: Optional[List[str]] = None
    customer_notes: Optional[str] = None
    is_pay_in_3: bool = Field(default=False, description="Flag indicating 3-installment payment option")
    return_url: Optional[str] = None
    cancel_url: Optional[str] = None


class CapturePayPalOrderRequest(PayPalShippingInfo):
    paypal_order_id: str
    items: Optional[List[CreateOrderItemPayload]] = None
    discount_codes: Optional[List[str]] = None
    customer_notes: Optional[str] = None
    is_pay_in_3: bool = False
