"""Request/response models of the PayPal plugin API."""

from typing import List, Optional

from pydantic import BaseModel, Field

from app.core.delivery_methods import DeliveryMethod
from app.schemas.order import CreateOrderItemPayload


class PayPalConfigResponse(BaseModel):
    is_configured: bool
    client_id: str
    environment: str
    currency: str
    supported_currencies: List[str] = Field(default_factory=list)


class PayPalShippingInfo(BaseModel):
    delivery_method: Optional[DeliveryMethod] = Field(default=None, description="Courier shipping (default) or store pickup")
    shipping_address: Optional[str] = Field(default=None, max_length=300)
    shipping_city: Optional[str] = Field(default=None, max_length=120)
    shipping_postal_code: Optional[str] = Field(default=None, max_length=30)
    shipping_name: Optional[str] = Field(default=None, max_length=150)
    shipping_phone: Optional[str] = Field(default=None, max_length=40)
    shipping_email: Optional[str] = Field(default=None, max_length=254)
    billing_same_as_shipping: bool = Field(default=True, description="False when the customer entered a different billing address")
    billing_name: Optional[str] = Field(default=None, max_length=150)
    billing_address: Optional[str] = Field(default=None, max_length=300)
    billing_city: Optional[str] = Field(default=None, max_length=120)
    billing_postal_code: Optional[str] = Field(default=None, max_length=30)


class CreatePayPalOrderRequest(PayPalShippingInfo):
    items: Optional[List[CreateOrderItemPayload]] = Field(default=None, max_length=200)
    amount: Optional[float] = Field(default=None, ge=0, description="Client amount hint (overridden by server calculation if items provided)")
    currency: Optional[str] = Field(
        default=None, max_length=10,
        description="Currency the customer wants to pay in; honoured only when enabled by the store and supported by PayPal",
    )
    reference_id: Optional[str] = Field(default=None, max_length=128)
    discount_codes: Optional[List[str]] = Field(default=None, max_length=20)
    customer_notes: Optional[str] = Field(default=None, max_length=2000)
    is_pay_in_3: bool = Field(default=False, description="Flag indicating 3-installment payment option")
    return_url: Optional[str] = Field(default=None, max_length=500)
    cancel_url: Optional[str] = Field(default=None, max_length=500)


class CapturePayPalOrderRequest(PayPalShippingInfo):
    paypal_order_id: str = Field(..., min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    items: Optional[List[CreateOrderItemPayload]] = Field(default=None, max_length=200)
    discount_codes: Optional[List[str]] = Field(default=None, max_length=20)
    customer_notes: Optional[str] = Field(default=None, max_length=2000)
    is_pay_in_3: bool = False
