"""Comprehensive tests for real PayPal integration (Sandbox & Production, Single & 3-Installments)."""

import pytest
from unittest.mock import MagicMock, patch
from fastapi.testclient import TestClient

from app.main import app
from app.plugins.paypal.service import (
    PayPalClient,
    PayPalAPIError,
    SANDBOX_BASE_URL,
    PRODUCTION_BASE_URL,
)
from app.plugins.paypal.plugin import PayPalPlugin
from tests.conftest import CUSTOMER_HEADERS, ADMIN_HEADERS, SELLER_HEADERS, make_auth_headers
from tests.template_source import template_source


def _variant_of(product_id: int) -> int:
    """Order lines must name a variant: use the product's first one."""
    from app.db.session import SessionLocal
    from app.db.models import ProductVariantORM
    with SessionLocal() as db:
        v = (db.query(ProductVariantORM).filter_by(product_id=product_id)
             .order_by(ProductVariantORM.sort_order, ProductVariantORM.id).first())
        return v.id


client = TestClient(app)

@pytest.fixture(autouse=True)
def _payment_simulation(monkeypatch):
    """PayPal is not configured in the test store: its sessions are simulated, which the core allows only
    with ALLOW_PAYMENT_SIMULATION in a test environment (DEBUG alone no longer enables it)."""
    from app.core.config import settings

    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
    monkeypatch.setattr(settings, "ALLOW_PAYMENT_SIMULATION", True)


def test_paypal_client_environment_and_urls():
    """Verify PayPalClient correctly switches between Sandbox and Production URLs."""
    sb_client = PayPalClient(client_id="sb_id", secret_key="sb_secret", environment="sandbox")
    assert sb_client.base_url == SANDBOX_BASE_URL
    assert sb_client.is_configured is True
    assert sb_client._get_auth_header().startswith("Basic ")

    prod_client = PayPalClient(client_id="live_id", secret_key="live_secret", environment="production")
    assert prod_client.base_url == PRODUCTION_BASE_URL
    assert prod_client.is_configured is True

    unconf_client = PayPalClient(client_id="", secret_key="", environment="sandbox")
    assert unconf_client.is_configured is False


def test_paypal_client_token_caching():
    """Verify that PayPalClient caches access tokens until expiration."""
    pp = PayPalClient(client_id="test_id", secret_key="test_secret", environment="sandbox")

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"access_token": "mock_token_123", "expires_in": 3600}

    with patch("httpx.Client.post", return_value=mock_resp) as mock_post:
        tok1 = pp.get_access_token()
        assert tok1 == "mock_token_123"
        assert mock_post.call_count == 1

        # Second call should use cache, not hit network
        tok2 = pp.get_access_token()
        assert tok2 == "mock_token_123"
        assert mock_post.call_count == 1


def test_paypal_client_create_and_capture_order():
    """Verify PayPalClient order creation and capture payloads."""
    pp = PayPalClient(client_id="test_id", secret_key="test_secret", environment="sandbox")
    pp._cached_token = "valid_tok"
    pp._token_expires_at = 9999999999.0

    mock_create_resp = MagicMock()
    mock_create_resp.status_code = 201
    mock_create_resp.json.return_value = {
        "id": "PP-ORDER-999",
        "status": "CREATED",
        "links": [{"rel": "approve", "href": "https://www.sandbox.paypal.com/checkoutnow?token=PP-ORDER-999"}],
    }

    with patch("httpx.Client.post", return_value=mock_create_resp) as mock_post:
        res = pp.create_order(amount=90.0, currency="EUR", reference_id="ORD-001", is_pay_in_3=True)
        assert res["id"] == "PP-ORDER-999"
        assert res["status"] == "CREATED"

        # Verify POST payload
        call_kwargs = mock_post.call_args.kwargs
        assert call_kwargs["json"]["intent"] == "CAPTURE"
        assert call_kwargs["json"]["purchase_units"][0]["amount"]["value"] == "90.00"
        assert call_kwargs["json"]["payment_source"]["paypal"]["experience_context"]["brand_name"] == "ZenShop"
        assert "application_context" not in call_kwargs["json"]


def test_paypal_public_config_endpoint():
    """Verify GET /api/v1/plugins/paypal/config returns public config without leaking secrets."""
    res = client.get("/api/v1/plugins/paypal/config")
    assert res.status_code == 200
    data = res.json()
    assert "is_configured" in data
    assert "client_id" in data
    assert "environment" in data
    assert "currency" in data
    # Secret must never be exposed
    assert "secret_key" not in data
    assert "paypal_secret_key" not in data


def test_paypal_create_order_endpoint():
    """Verify POST /api/v1/plugins/paypal/create-order generates valid order ID for a signed-in user."""
    body = {"items": [{"product_id": 1, "variant_id": _variant_of(1), "quantity": 1}], "currency": "EUR", "is_pay_in_3": True}
    # SECURITY: anonymous sessions are refused (they could later be claimed by anyone).
    assert client.post("/api/v1/plugins/paypal/create-order", json=body).status_code == 401

    res = client.post("/api/v1/plugins/paypal/create-order", json=body, headers=CUSTOMER_HEADERS)
    assert res.status_code == 200
    data = res.json()
    assert "order_id" in data
    assert "status" in data
    assert "environment" in data


def test_paypal_create_order_binds_cookie_authenticated_user():
    """Finding 02: a user authenticated only through the HttpOnly cookie owns the session."""
    from app.core.config import settings
    from app.core.security import create_access_token
    from app.db.session import SessionLocal
    from app.plugins.paypal.models import PayPalTransactionORM

    token = create_access_token({"sub": "4", "user_id": 4, "role": "customer"})
    from tests.conftest import bound_csrf_token
    csrf = bound_csrf_token(token)
    cookie_client = TestClient(app, cookies={"zenshop_customer_token": token, settings.CSRF_COOKIE_NAME: csrf})
    res = cookie_client.post(
        "/api/v1/plugins/paypal/create-order",
        json={"items": [{"product_id": 1, "variant_id": _variant_of(1), "quantity": 1}]},
        headers={"X-CSRF-Token": csrf, "Origin": "http://testserver"},
    )
    assert res.status_code == 200, res.text
    with SessionLocal() as db:
        tx = db.query(PayPalTransactionORM).filter_by(paypal_order_id=res.json()["order_id"]).one()
        assert tx.user_id == 4


def test_paypal_plugin_registers_api_router_and_widgets():
    """Verify PayPalPlugin exposes API router and custom layout widgets with self-contained templates."""
    plugin = PayPalPlugin()
    assert plugin.get_api_router() is not None

    widgets = plugin.get_custom_layout_widgets()
    assert len(widgets) == 2

    btn_widget = next(w for w in widgets if w["widget_id"] == "paypal_button_widget")
    pay3_widget = next(w for w in widgets if w["widget_id"] == "paypal_pay_in_3_widget")

    assert btn_widget["grapesjs_block"]["id"] == "zenshop-plugin-paypal"
    assert "zenshop-paypal-single-wrapper" in btn_widget["grapesjs_block"]["content"]

    assert pay3_widget["grapesjs_block"]["id"] == "zenshop-plugin-paypal-pay-in-3"
    assert "zenshop-paypal-pay-in-3" in pay3_widget["grapesjs_block"]["content"]
    assert "paypal_pay_in_3_widget" in pay3_widget["grapesjs_block"]["content"]


def test_paypal_plugin_models_decoupled_from_core():
    """Verify PayPalTransactionORM is encapsulated inside the paypal plugin, not in core app.db.models."""
    import app.db.models as core_models
    from app.plugins.paypal.models import PayPalTransactionORM

    assert not hasattr(core_models, "PayPalTransactionORM")
    plugin = PayPalPlugin()
    models = plugin.get_models()
    assert PayPalTransactionORM in models


def test_paypal_plugin_storefront_hooks_and_template():
    """Verify PayPalPlugin exposes storefront script hook and template is decoupled from core storefront."""
    from pathlib import Path
    plugin = PayPalPlugin()

    # 1. Storefront script hook registration
    scripts = plugin.get_storefront_scripts()
    assert "paypal/templates/checkout_return.jinja2" in scripts

    hooks = plugin.get_storefront_hooks()
    assert "storefront_scripts" in hooks
    assert "paypal/templates/checkout_return.jinja2" in hooks["storefront_scripts"]

    # 2. Template exists in plugin templates directory
    import app.plugins.paypal as paypal_package
    plugin_template_path = Path(paypal_package.__file__).resolve().parent / "templates" / "checkout_return.jinja2"
    assert plugin_template_path.exists()
    content = plugin_template_path.read_text(encoding="utf-8")
    assert "checkPayPalCheckoutReturn" in content
    assert "/api/v1/plugins/paypal/capture-order" in content

    # 3. Core storefront.jinja2 is decoupled from PayPal return callback code
    storefront_content = template_source("storefront.jinja2")
    assert "checkPayPalCheckoutReturn" not in storefront_content
    assert "plugin_storefront_scripts" in storefront_content


def test_paypal_sim_bypass_rejected():
    """Verify C-03: Arbitrary sim_ order ID cannot bypass capture or create uncaptured orders."""
    res = client.post(
        "/api/v1/plugins/paypal/capture-order",
        json={
            "paypal_order_id": "sim_evil_bypass_123",
            "items": [{"product_id": 1, "variant_id": _variant_of(1), "quantity": 1}],
        },
        headers=CUSTOMER_HEADERS,
    )
    assert res.status_code == 400
    assert "PayPal transaction not found" in res.json()["detail"]


def test_paypal_approved_status_rejected_only_completed():
    """Verify C-03: Orders with status APPROVED are rejected; only COMPLETED is acceptable."""
    create_res = client.post(
        "/api/v1/plugins/paypal/create-order",
        json={"items": [{"product_id": 1, "variant_id": _variant_of(1), "quantity": 1}], "currency": "EUR"},
        headers=CUSTOMER_HEADERS,
    )
    assert create_res.status_code == 200
    order_id = create_res.json()["order_id"]

    mock_capture_resp = {
        "id": order_id,
        "status": "APPROVED",
        "purchase_units": [{
            "payments": {
                "captures": [{
                    "id": "CAP-001",
                    "status": "APPROVED",
                    "amount": {"value": "49.90", "currency_code": "EUR"},
                }]
            }
        }]
    }

    with patch("app.plugins.paypal.service.PayPalClient.capture_order", return_value=mock_capture_resp):
        with patch("app.plugins.paypal.service.PayPalClient.is_configured", True):
            res = client.post(
                "/api/v1/plugins/paypal/capture-order",
                json={"paypal_order_id": order_id},
                headers=CUSTOMER_HEADERS,
            )
            assert res.status_code == 400
            assert "Only the COMPLETED status is considered valid" in res.json()["detail"]


def test_paypal_amount_reconciliation_fails_on_mismatch():
    """Verify C-03: Capture fails if PayPal captured amount or currency does not match server calculation."""
    create_res = client.post(
        "/api/v1/plugins/paypal/create-order",
        json={"items": [{"product_id": 1, "variant_id": _variant_of(1), "quantity": 1}], "currency": "EUR"},
        headers=CUSTOMER_HEADERS,
    )
    assert create_res.status_code == 200
    order_id = create_res.json()["order_id"]

    mock_capture_resp = {
        "id": order_id,
        "status": "COMPLETED",
        "purchase_units": [{
            "payments": {
                "captures": [{
                    "id": "CAP-TAMPER",
                    "status": "COMPLETED",
                    "amount": {"value": "0.01", "currency_code": "EUR"},
                }]
            }
        }]
    }

    with patch("app.plugins.paypal.service.PayPalClient.capture_order", return_value=mock_capture_resp):
        with patch("app.plugins.paypal.service.PayPalClient.is_configured", True):
            res = client.post(
                "/api/v1/plugins/paypal/capture-order",
                json={"paypal_order_id": order_id},
                headers=CUSTOMER_HEADERS,
            )
            assert res.status_code == 400
            assert "Amount reconciliation failed" in res.json()["detail"]


def test_paypal_cart_tampering_prevented_uses_server_snapshot():
    """Verify C-03: Cart items cannot be substituted after checkout order authorization."""
    create_res = client.post(
        "/api/v1/plugins/paypal/create-order",
        json={
            "items": [{"product_id": 1, "variant_id": _variant_of(1), "quantity": 1}],
            "shipping_address": "Via Test 1",
            "shipping_city": "Milan",
        },
        headers=CUSTOMER_HEADERS,
    )
    assert create_res.status_code == 200
    order_id = create_res.json()["order_id"]
    calculated_amount = create_res.json()["amount"]

    mock_capture_resp = {
        "id": order_id,
        "status": "COMPLETED",
        "purchase_units": [{
            "payments": {
                "captures": [{
                    "id": "CAP-LEGIT",
                    "status": "COMPLETED",
                    "amount": {"value": f"{calculated_amount:.2f}", "currency_code": "EUR"},
                }]
            }
        }]
    }

    with patch("app.plugins.paypal.service.PayPalClient.capture_order", return_value=mock_capture_resp):
        with patch("app.plugins.paypal.service.PayPalClient.is_configured", True):
            # Client attempts to substitute items in capture request with product 2 and quantity 99
            res = client.post(
                "/api/v1/plugins/paypal/capture-order",
                json={
                    "paypal_order_id": order_id,
                    "items": [{"product_id": 2, "variant_id": _variant_of(2), "quantity": 99}],
                },
                headers=CUSTOMER_HEADERS,
            )
            assert res.status_code == 200

            # The resulting order must contain product 1 with quantity 1 (immutable server snapshot)
            from app.db.session import SessionLocal
            from app.db.models import OrderORM
            with SessionLocal() as db_session:
                db_order = db_session.query(OrderORM).filter_by(id=res.json()["order_id"]).first()
                assert len(db_order.items) == 1
                assert db_order.items[0].product_id == 1
                assert db_order.items[0].quantity == 1


def test_paypal_unauthorized_user_rejected():
    """Verify C-03: User B cannot capture a PayPal transaction created by User A."""
    create_res = client.post(
        "/api/v1/plugins/paypal/create-order",
        json={"items": [{"product_id": 1, "variant_id": _variant_of(1), "quantity": 1}], "currency": "EUR"},
        headers=CUSTOMER_HEADERS,  # user_id 4
    )
    assert create_res.status_code == 200
    order_id = create_res.json()["order_id"]

    from app.core.utils import utc_now
    from app.db.session import SessionLocal
    from app.db.models import RoleORM, UserORM
    with SessionLocal() as db:
        other = db.query(UserORM).filter_by(email="paypal_other_cust@example.com").first()
        if not other:
            cust_role = db.query(RoleORM).filter_by(name="customer").first()
            other = UserORM(
                email="paypal_other_cust@example.com",
                password="$2b$12$dummyhashedpasswordvalue",
                role_id=cust_role.id,
                is_active=True,
            )
            db.add(other)
            db.commit()
            db.refresh(other)
        # A confirmed address, so the refusal below is about ownership and not about e-mail verification.
        other.email_verified_at = utc_now()
        db.commit()
        other_headers = make_auth_headers(user_id=other.id, role="customer")

    res = client.post(
        "/api/v1/plugins/paypal/capture-order",
        json={"paypal_order_id": order_id},
        headers=other_headers,
    )
    assert res.status_code == 403
    assert "Unauthorized access" in res.json()["detail"]


def test_paypal_idempotency_returns_same_order():
    """Verify C-03: Repeated capture calls for the same PayPal order return the existing order idempotently."""
    create_res = client.post(
        "/api/v1/plugins/paypal/create-order",
        json={
            "items": [{"product_id": 1, "variant_id": _variant_of(1), "quantity": 1}],
            "shipping_address": "Via Roma 1",
            "shipping_city": "Roma",
        },
        headers=CUSTOMER_HEADERS,
    )
    assert create_res.status_code == 200
    order_id = create_res.json()["order_id"]
    calculated_amount = create_res.json()["amount"]

    mock_capture_resp = {
        "id": order_id,
        "status": "COMPLETED",
        "purchase_units": [{
            "payments": {
                "captures": [{
                    "id": "CAP-IDEM",
                    "status": "COMPLETED",
                    "amount": {"value": f"{calculated_amount:.2f}", "currency_code": "EUR"},
                }]
            }
        }]
    }

    with patch("app.plugins.paypal.service.PayPalClient.capture_order", return_value=mock_capture_resp):
        with patch("app.plugins.paypal.service.PayPalClient.is_configured", True):
            res1 = client.post(
                "/api/v1/plugins/paypal/capture-order",
                json={"paypal_order_id": order_id},
                headers=CUSTOMER_HEADERS,
            )
            assert res1.status_code == 200
            order_num = res1.json()["order_number"]

            # Second capture call with same order_id returns the existing order
            res2 = client.post(
                "/api/v1/plugins/paypal/capture-order",
                json={"paypal_order_id": order_id},
                headers=CUSTOMER_HEADERS,
            )
            assert res2.status_code == 200
            assert res2.json()["order_number"] == order_num
            assert res2.json().get("idempotent") is True


def _transmission_headers(signature):
    """The headers PayPal signs a webhook with (the endpoint refuses requests without all of them)."""
    return {
        "PAYPAL-TRANSMISSION-ID": "tid-1", "PAYPAL-TRANSMISSION-TIME": "2026-11-30T10:00:00Z",
        "PAYPAL-CERT-URL": "https://api.paypal.com/v1/notifications/certs/CERT-1", "PAYPAL-AUTH-ALGO": "SHA256withRSA",
        "PAYPAL-TRANSMISSION-SIG": signature,
    }


def test_paypal_webhook_signature_verification(monkeypatch):
    """Verify C-03: Webhook endpoint rejects invalid signatures and processes valid signatures idempotently."""
    # A Webhook ID must be configured: there is no built-in test ID any more (R2-06).
    monkeypatch.setattr("app.plugins.paypal.router.default_webhook_id", lambda: "WH-TEST")
    # Missing signature -> 400
    res_no_sig = client.post(
        "/api/v1/plugins/paypal/webhook",
        json={"event_type": "PAYMENT.CAPTURE.COMPLETED"},
    )
    assert res_no_sig.status_code == 400

    # Invalid signature -> 400
    res_bad_sig = client.post(
        "/api/v1/plugins/paypal/webhook",
        json={"event_type": "PAYMENT.CAPTURE.COMPLETED"},
        headers=_transmission_headers("invalid_sig_xyz"),
    )
    assert res_bad_sig.status_code == 400

    # A signature PayPal confirms -> 200 (PayPal's verification API is replaced by a double)
    with patch.object(PayPalClient, "verify_webhook_signature", return_value=True):
        res_ok = client.post(
            "/api/v1/plugins/paypal/webhook",
            json={
                "event_type": "PAYMENT.CAPTURE.COMPLETED",
                "resource": {"id": "tx_mock_webhook_123"},
            },
            headers=_transmission_headers("any_sig"),
        )
    assert res_ok.status_code == 200
    assert res_ok.json()["status"] == "success"


def test_paypal_webhook_mock_signature_rejected_in_production():
    """Verify Vulnerability 14 / R2-06: fixed "mock" signatures are never accepted, not even under pytest."""
    res = client.post(
        "/api/v1/plugins/paypal/webhook",
        json={
            "event_type": "PAYMENT.CAPTURE.COMPLETED",
            "resource": {"id": "tx_mock_prod_123"},
        },
        headers=_transmission_headers("valid_mock_sig"),
    )
    assert res.status_code in (400, 500)

    unconfigured = PayPalClient(client_id="", secret_key="", webhook_id="WH-CUSTOM-ID")
    for sig in ("valid_mock_signature", "valid_sig", "valid_mock_sig"):
        assert unconfigured.verify_webhook_signature(
            transmission_id="trans_1",
            transmission_time="time_1",
            cert_url="https://api.paypal.com/cert",
            auth_algo="SHA256withRSA",
            transmission_sig=sig,
            webhook_id="WH-CUSTOM-ID",
            webhook_event={},
        ) is False
    assert not hasattr(PayPalClient, "_is_test_env")


def test_paypal_webhook_dynamic_webhook_id_used():
    """Verify Vulnerability 14: Webhook ID configured dynamically in backoffice is passed to verification."""
    from app.db.session import SessionLocal
    from app.controllers.settings import SettingsController

    custom_wh_id = "WH-DYNAMIC-BACKOFFICE-999"
    with SessionLocal() as db_session:
        ctrl = SettingsController(db=db_session)
        s = ctrl.get_or_create_settings()
        extra = dict(s.extra_settings or {})
        extra["paypal_webhook_id"] = custom_wh_id
        s.extra_settings = extra
        db_session.commit()

    captured_args = {}

    def mock_verify(*args, **kwargs):
        captured_args.update(kwargs)
        return True

    with patch.object(PayPalClient, "verify_webhook_signature", side_effect=mock_verify):
        res = client.post(
            "/api/v1/plugins/paypal/webhook",
            json={"event_type": "PAYMENT.CAPTURE.COMPLETED"},
            headers=_transmission_headers("some_sig"),
        )
        assert res.status_code == 200
        assert captured_args.get("webhook_id") == custom_wh_id





def test_paypal_create_order_rejects_client_chosen_amount():
    """SECURITY: an amount without cart items must be rejected (no client-chosen charge amount)."""
    res = client.post(
        "/api/v1/plugins/paypal/create-order",
        json={"amount": 0.01, "currency": "EUR"},
        headers=CUSTOMER_HEADERS,
    )
    assert res.status_code == 400


def test_paypal_create_order_redirect_urls_forced_to_store_origin():
    """SECURITY: return/cancel URLs are rebuilt on the store origin (no open redirect via PayPal)."""
    with patch("app.plugins.paypal.service.PayPalClient.is_configured", True):
        with patch("app.plugins.paypal.service.PayPalClient.create_order", return_value={"id": "PP-REDIR", "status": "CREATED", "links": []}) as mock_create:
            res = client.post(
                "/api/v1/plugins/paypal/create-order",
                json={
                    "items": [{"product_id": 1, "variant_id": _variant_of(1), "quantity": 1}],
                    "return_url": "https://evil.example/phish?x=1",
                    "cancel_url": "//evil.example/cancel",
                },
                headers=CUSTOMER_HEADERS,
            )
            assert res.status_code == 200
            kwargs = mock_create.call_args.kwargs
            assert "evil.example" not in kwargs["return_url"]
            assert kwargs["return_url"].endswith("/phish?x=1")
            assert "evil.example" not in kwargs["cancel_url"]


def test_paypal_create_order_ignores_client_currency():
    """SECURITY: the currency is the store's configured one, never the client-supplied value."""
    with patch("app.plugins.paypal.service.PayPalClient.is_configured", True):
        with patch("app.plugins.paypal.service.PayPalClient.create_order", return_value={"id": "PP-CUR", "status": "CREATED", "links": []}) as mock_create:
            res = client.post(
                "/api/v1/plugins/paypal/create-order",
                json={"items": [{"product_id": 1, "variant_id": _variant_of(1), "quantity": 1}], "currency": "JPY"},
                headers=CUSTOMER_HEADERS,
            )
            assert res.status_code == 200
            assert res.json()["currency"] != "JPY"
            assert mock_create.call_args.kwargs["currency"] != "JPY"


def test_paypal_simulated_checkout_end_to_end_is_idempotent(monkeypatch):
    """Finding 02: create -> capture creates one order; a repeated capture returns the same order."""
    from app.core.config import settings
    from app.db.session import SessionLocal
    from app.plugins.paypal.models import PayPalTransactionORM

    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
    monkeypatch.setattr(settings, "ALLOW_PAYMENT_SIMULATION", True)
    body = {"items": [{"product_id": 1, "variant_id": _variant_of(1), "quantity": 1}], "shipping_address": "Via Roma 1",
            "shipping_city": "Roma", "shipping_postal_code": "00100", "shipping_name": "Luigi"}
    created = client.post("/api/v1/plugins/paypal/create-order", json=body, headers=CUSTOMER_HEADERS)
    assert created.status_code == 200, created.text
    order_ref = created.json()["order_id"]

    # Another account can never capture (or claim) this session.
    stolen = client.post("/api/v1/plugins/paypal/capture-order", json={"paypal_order_id": order_ref}, headers=ADMIN_HEADERS)
    assert stolen.status_code == 403

    first = client.post("/api/v1/plugins/paypal/capture-order", json={"paypal_order_id": order_ref}, headers=CUSTOMER_HEADERS)
    assert first.status_code == 200, first.text
    second = client.post("/api/v1/plugins/paypal/capture-order", json={"paypal_order_id": order_ref}, headers=CUSTOMER_HEADERS)
    assert second.status_code == 200, second.text
    assert second.json()["order_id"] == first.json()["order_id"]
    assert second.json().get("idempotent") is True

    with SessionLocal() as db:
        tx = db.query(PayPalTransactionORM).filter_by(paypal_order_id=order_ref).one()
        assert (tx.status, tx.user_id, tx.order_id) == ("COMPLETED", 4, first.json()["order_id"])
