"""Order placement is throttled per account; PayPal checkout creation per IP."""

from fastapi.testclient import TestClient

from app.core import rate_limit
from app.core.config import settings
from app.main import app
from tests.conftest import CUSTOMER_HEADERS, SELLER_HEADERS

client = TestClient(app)


def _place_order(headers, ip):
    return client.post(
        f"{settings.API_V1_STR}/orders/",
        json={"items": [], "shipping_address": "Via Roma 1"},
        headers={**headers, "X-Forwarded-For": ip},
    )






def test_paypal_create_order_is_throttled_per_ip(monkeypatch):
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(settings, "RATE_LIMIT_CHECKOUT_MAX", 2)
    rate_limit.checkout_limiter.reset()
    url = f"{settings.API_V1_STR}/plugins/paypal/create-order"
    statuses = [client.post(url, json={"items": []}).status_code for _ in range(4)]
    if all(s == 404 for s in statuses):
        import pytest
        pytest.skip("PayPal plugin routes not mounted in this configuration")
    assert statuses[:2].count(429) == 0
    assert statuses[2:] == [429, 429]
