"""Request/response models of the PayPal plugin API."""

import re
from typing import Annotated, List, Optional

from pydantic import BaseModel, Field, field_validator

from app.core.delivery_methods import DeliveryMethod
from app.schemas.order import CreateOrderItemPayload, iso_country_or_none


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
    shipping_country: Optional[str] = Field(default=None, description="ISO 3166-1 alpha-2: decides the VAT country")
    shipping_name: Optional[str] = Field(default=None, max_length=150)
    shipping_phone: Optional[str] = Field(default=None, max_length=40)
    shipping_email: Optional[str] = Field(default=None, max_length=254)
    billing_same_as_shipping: bool = Field(default=True, description="False when the customer entered a different billing address")
    billing_name: Optional[str] = Field(default=None, max_length=150)
    billing_address: Optional[str] = Field(default=None, max_length=300)
    billing_city: Optional[str] = Field(default=None, max_length=120)
    billing_postal_code: Optional[str] = Field(default=None, max_length=30)
    billing_country: Optional[str] = Field(default=None, description="ISO 3166-1 alpha-2 (default: shipping)")

    @field_validator("shipping_country", "billing_country", mode="before")
    @classmethod
    def _iso_country(cls, value):
        return iso_country_or_none(value)

    @field_validator("shipping_email", mode="before")
    @classmethod
    def _valid_email(cls, value):
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        email = str(value).strip()
        if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
            raise ValueError("Invalid shipping_email format")
        return email


class CreatePayPalOrderRequest(PayPalShippingInfo):
    items: Optional[List[CreateOrderItemPayload]] = Field(default=None, max_length=200)
    amount: Optional[float] = Field(default=None, ge=0, description="Client amount hint (overridden by server calculation if items provided)")
    currency: Optional[str] = Field(
        default=None, max_length=10,
        description="Currency the customer wants to pay in; honoured only when enabled by the store and supported by PayPal",
    )
    reference_id: Optional[str] = Field(default=None, max_length=128)
    discount_codes: Optional[List[Annotated[str, Field(max_length=64)]]] = Field(default=None, max_length=20)
    customer_notes: Optional[str] = Field(default=None, max_length=2000)
    is_pay_in_3: bool = Field(default=False, description="Flag indicating 3-installment payment option")
    locale: Optional[str] = Field(default=None, max_length=10, description="BCP-47 locale (e.g. it-IT, de-DE, fr-FR, es-ES)")

    @field_validator("locale", mode="before")
    @classmethod
    def _paypal_locale(cls, value):
        """Only a well-formed language-REGION tag reaches PayPal; anything else falls back to PayPal's default."""
        if not isinstance(value, str):
            return None
        tag = value.strip().replace("_", "-")
        if not re.fullmatch(r"[a-z]{2}-[A-Z]{2}", tag):
            return None
        return tag
    return_url: Optional[str] = Field(default=None, max_length=500)
    cancel_url: Optional[str] = Field(default=None, max_length=500)


class CapturePayPalOrderRequest(PayPalShippingInfo):
    paypal_order_id: str = Field(..., min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    items: Optional[List[CreateOrderItemPayload]] = Field(default=None, max_length=200)
    discount_codes: Optional[List[Annotated[str, Field(max_length=64)]]] = Field(default=None, max_length=20)
    customer_notes: Optional[str] = Field(default=None, max_length=2000)
    is_pay_in_3: bool = False
