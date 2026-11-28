from tests.stock_helpers import set_product_stock
from app.services.size_pricing import effective_product_stock
import pytest
from starlette.testclient import TestClient
from app.core.config import settings
from app.db.models import ProductORM, ProductVariantORM, OrderORM
from app.controllers.order import OrderController
from app.core.exceptions import BusinessRuleViolationError


def test_client_cannot_claim_paypal_payment_method(client: TestClient, customer_headers, test_product):
    """SECURITY: PayPal orders are only created by the verified PayPal capture flow."""
    payload = {
        "items": [{"product_id": test_product.id, "quantity": 1}],
        "payment_method": "PayPal",
        "payment_reference": "FAKE-TX",
    }
    res = client.post(f"{settings.API_V1_STR}/orders/", json=payload, headers=customer_headers)
    assert res.status_code == 400
