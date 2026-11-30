"""Tests verifying error masking and information disclosure prevention for PayPal and internal exceptions.

Addresses:
- Internal exceptions and PayPal details are leaked in client responses (CWE-209).
"""

import pytest
from unittest.mock import patch, MagicMock
from fastapi.testclient import TestClient

from app.main import app
from app.plugins.paypal.service import PayPalAPIError
from tests.conftest import CUSTOMER_HEADERS, ADMIN_HEADERS

client = TestClient(app)

@pytest.fixture(autouse=True)
def _payment_simulation(monkeypatch):
    """PayPal is not configured in the test store: its sessions are simulated, which the core allows only
    with ALLOW_PAYMENT_SIMULATION in a test environment (DEBUG alone no longer enables it)."""
    from app.core.config import settings

    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
    monkeypatch.setattr(settings, "ALLOW_PAYMENT_SIMULATION", True)


def _variant_of(product_id: int) -> int:
    """Order lines must name a variant: use the product's first one."""
    from app.db.session import SessionLocal
    from app.db.models import ProductVariantORM
    with SessionLocal() as db:
        v = (db.query(ProductVariantORM).filter_by(product_id=product_id)
             .order_by(ProductVariantORM.sort_order, ProductVariantORM.id).first())
        return v.id


def test_paypal_create_order_masks_internal_api_errors():
    """Verify PayPal order creation error returns a sanitized message without raw API/network details."""
    raw_sensitive_error = 'PayPal authentication failed (HTTP 401): {"error":"invalid_client","error_description":"Client Authentication failed","debug_id":"12345abc"}'

    with patch("app.plugins.paypal.service.PayPalClient.is_configured", True):
        with patch("app.plugins.paypal.service.PayPalClient.create_order", side_effect=PayPalAPIError(raw_sensitive_error, status_code=401, details={"debug_id": "12345abc"})):
            res = client.post(
                "/api/v1/plugins/paypal/create-order",
                json={
                    "items": [{"product_id": 1, "variant_id": _variant_of(1), "quantity": 1}],
                    "shipping_address": "Via Roma 1",
                    "shipping_city": "Roma",
                },
                headers=CUSTOMER_HEADERS,
            )
            assert res.status_code == 400
            detail = res.json()["detail"]
            # Must NOT contain internal debug IDs, status codes, or raw JSON payloads
            assert "invalid_client" not in detail
            assert "debug_id" not in detail
            assert "12345abc" not in detail
            assert "PayPal authentication failed" not in detail
            # Must provide a generic, safe client message
            assert "Unable to start the PayPal payment" in detail


def test_paypal_capture_order_masks_internal_api_errors():
    """Verify PayPal capture error returns a sanitized message without raw API/network details."""
    raw_sensitive_error = 'PayPal order capture failed (HTTP 422): {"name":"UNPROCESSABLE_ENTITY","message":"The requested action could not be performed","debug_id":"sec_debug_999"}'

    # Create mock session
    create_res = client.post(
        "/api/v1/plugins/paypal/create-order",
        json={
            "items": [{"product_id": 1, "variant_id": _variant_of(1), "quantity": 1}],
            "shipping_address": "Via Roma 1",
            "shipping_city": "Roma",
        },
        headers=CUSTOMER_HEADERS,
    )
    order_id = create_res.json()["order_id"]

    with patch("app.plugins.paypal.service.PayPalClient.is_configured", True):
        with patch("app.plugins.paypal.service.PayPalClient.capture_order", side_effect=PayPalAPIError(raw_sensitive_error, status_code=422, details={"debug_id": "sec_debug_999"})):
            res = client.post(
                "/api/v1/plugins/paypal/capture-order",
                json={"paypal_order_id": order_id},
                headers=CUSTOMER_HEADERS,
            )
            assert res.status_code == 400
            detail = res.json()["detail"]
            assert "UNPROCESSABLE_ENTITY" not in detail
            assert "sec_debug_999" not in detail
            assert "debug_id" not in detail
            assert "Unable to complete the PayPal payment" in detail


def test_paypal_capture_order_creation_internal_error_is_masked():
    """Verify internal order registration failure during capture does not leak DB exceptions or SQL."""
    create_res = client.post(
        "/api/v1/plugins/paypal/create-order",
        json={
            "items": [{"product_id": 1, "variant_id": _variant_of(1), "quantity": 1}],
            "shipping_address": "Via Roma 1",
            "shipping_city": "Roma",
        },
        headers=CUSTOMER_HEADERS,
    )
    order_id = create_res.json()["order_id"]

    with patch("app.plugins.paypal.service.PayPalClient.is_configured", True):
        with patch("app.plugins.paypal.service.PayPalClient.capture_order", return_value={"status": "COMPLETED", "purchase_units": [{"payments": {"captures": [{"status": "COMPLETED", "id": "tx_test_123", "amount": {"value": str(create_res.json()["amount"]), "currency_code": "EUR"}}]}}]}):
            with patch("app.controllers.order.OrderController.create_order", side_effect=Exception("OperationalError: (sqlite3.OperationalError) no such column: sensitive_internal_table.secret")), \
                    patch("app.plugins.paypal.service.PayPalClient.refund_capture", return_value={"id": "REF-1"}) as refund:
                res = client.post(
                    "/api/v1/plugins/paypal/capture-order",
                    json={"paypal_order_id": order_id},
                    headers=CUSTOMER_HEADERS,
                )
                assert res.status_code == 400
                detail = res.json()["detail"]
                assert "OperationalError" not in detail
                assert "sqlite3" not in detail
                assert "sensitive_internal_table" not in detail
                # The capture is refunded automatically (M-02) and the message stays generic.
                assert detail.startswith("An error occurred while recording the order.")
                refund.assert_called_once()
