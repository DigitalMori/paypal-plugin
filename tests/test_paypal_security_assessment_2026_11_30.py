"""Regression tests of the 2026-11-30 combined assessment (ZenShop core + payment plugins), PayPal side.

M-01..M-04, L-03 and L-05 are covered next to the checkout and webhook tests (test_paypal_checkout_services.py).
"""

import inspect
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from app.plugins.paypal import service as paypal_service
from app.plugins.paypal.service import (
    PayPalAPIError,
    PayPalClient,
    build_paypal_client,
    normalize_environment,
    production_environment_of,
    sanitize_paypal_error,
)


# ---- M-05: the webhook never blocks the event loop -----------------------------------

def test_m05_webhook_runs_the_handler_in_a_threadpool():
    from app.plugins.paypal import router

    source = inspect.getsource(router.handle_paypal_webhook)
    assert "run_in_threadpool(handler.handle" in source
    assert "has_transmission_headers" in source


def test_m05_unsigned_requests_never_reach_paypal():
    from app.plugins.paypal.webhooks import has_transmission_headers

    full = {
        "paypal-transmission-id": "1", "paypal-transmission-time": "t", "paypal-cert-url": "https://api.paypal.com/c",
        "paypal-auth-algo": "SHA256withRSA", "paypal-transmission-sig": "s",
    }
    assert has_transmission_headers(full)
    for missing in full:
        assert not has_transmission_headers({k: v for k, v in full.items() if k != missing})


def test_m05_oauth_token_is_cached_across_clients(monkeypatch):
    calls = []

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, url, **kw):
            calls.append(url)
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})

    monkeypatch.setattr(paypal_service.httpx, "Client", FakeClient)
    monkeypatch.setattr(paypal_service, "_TOKEN_CACHE", {})
    for _ in range(3):
        assert PayPalClient("id_m05", "secret_m05", "sandbox").get_access_token() == "tok"
    assert len(calls) == 1


# ---- L-04: no sandbox payments on a production store ------------------------------------

def test_l04_environment_is_one_of_two_values():
    assert normalize_environment("production") == "production"
    assert normalize_environment(" Live ") == "production"
    assert normalize_environment("sandbox") == "sandbox"
    assert normalize_environment(None) == "sandbox"
    assert normalize_environment("prodution") == ""
    assert PayPalClient("id", "secret", "prodution").is_configured is False


def test_l04_sandbox_is_disabled_on_a_production_store():
    production = SimpleNamespace(is_production=True)
    assert production_environment_of(production, "sandbox") == ""
    assert production_environment_of(production, "production") == "production"
    assert production_environment_of(SimpleNamespace(is_production=False), "sandbox") == "sandbox"
    extra = {"paypal_client_id": "id", "paypal_secret_key": "secret", "paypal_environment": "sandbox"}
    assert build_paypal_client(extra, app_settings=production).is_configured is False
    assert build_paypal_client(dict(extra, paypal_environment="production"), app_settings=production).is_configured is True


# ---- L-01 / L-02: account deletion and PII retention ------------------------------------

def test_l01_customer_with_an_unsettled_payment_cannot_be_deleted():
    from app.plugins.paypal.plugin import PayPalPlugin

    session = MagicMock()
    captured = SimpleNamespace(paypal_order_id="PP1", capture_id="CAP1", status="CAPTURED")
    session.query.return_value.filter.return_value.all.return_value = [captured]
    plugin = PayPalPlugin(settings_loader=lambda _s: SimpleNamespace(extra_settings={}))
    reasons = plugin.user_deletion_blockers(7, session)
    assert len(reasons) == 1 and "CAP1" in reasons[0]
    session.query.return_value.filter.return_value.all.return_value = []
    assert plugin.user_deletion_blockers(7, session) == []


def test_l01_user_relation_leaves_deletion_to_the_database_and_the_hook():
    from sqlalchemy.orm import configure_mappers

    from app.db.models import UserORM
    from app.plugins.paypal.models import PayPalTransactionORM  # noqa: F401 (registers the backref)
    from app.plugins.paypal.plugin import PayPalPlugin

    configure_mappers()
    assert UserORM.paypal_transactions.property.passive_deletes is True
    assert callable(getattr(PayPalPlugin, "on_user_delete", None))


def test_l02_stale_pii_is_redacted(db_session):
    from datetime import timedelta

    from app.core.utils import utc_now
    from app.db.models import UserORM
    from app.plugins.paypal.models import PayPalTransactionORM
    from app.plugins.paypal.repository import PayPalTransactionRepository

    user = db_session.query(UserORM).first()
    old = utc_now() - timedelta(days=40)
    rows = {
        status: PayPalTransactionORM(
            paypal_order_id=f"L02-{status}", user_id=user.id, amount=10.0, currency="EUR", status=status,
            cart_items=[], shipping_info={"shipping_name": "Mario Rossi"}, customer_notes="call me", created_at=old,
        )
        for status in ("CREATED", "COMPLETED", "CAPTURED", "DISPUTED")
    }
    db_session.add_all(rows.values())
    db_session.commit()
    repo = PayPalTransactionRepository(db_session)
    repo.redact_stale_pii(utc_now() - timedelta(days=30), utc_now() - timedelta(days=180))
    repo.commit()
    for status, tx in rows.items():
        db_session.refresh(tx)
    assert rows["CREATED"].shipping_info == {} and rows["COMPLETED"].customer_notes is None
    assert rows["CAPTURED"].shipping_info == {"shipping_name": "Mario Rossi"}  # still owed: kept
    assert rows["DISPUTED"].shipping_info == {"shipping_name": "Mario Rossi"}  # dispute period: kept
    for tx in rows.values():
        db_session.delete(tx)
    db_session.commit()


# ---- I-03: no PayPal response bodies in exceptions or logs ------------------------------

def test_i03_errors_never_carry_the_response_body():
    body = {"name": "UNPROCESSABLE_ENTITY", "debug_id": "dbg1", "message": "payer jane@example.com",
            "details": [{"issue": "ORDER_ALREADY_CAPTURED", "description": "jane@example.com"}],
            "payer": {"email_address": "jane@example.com"}}
    error = paypal_service._api_error("order capture", httpx.Response(422, json=body))
    assert "jane@example.com" not in str(error)
    assert sanitize_paypal_error(error.details) == {"name": "UNPROCESSABLE_ENTITY", "debug_id": "dbg1", "issues": ["ORDER_ALREADY_CAPTURED"]}
    assert isinstance(error, PayPalAPIError) and error.status_code == 422


def test_i02_unused_gateway_with_mock_signatures_is_gone():
    import importlib.util

    assert importlib.util.find_spec("app.plugins.paypal.gateway") is None
    with pytest.raises(ImportError):
        from app.core.payment import MockPaymentGateway  # noqa: F401


# ---- R2-02: nothing about the customer is kept in the browser; only PayPal URLs are followed ---

def _template(name):
    from pathlib import Path

    import app.plugins.paypal as paypal_package
    return (Path(paypal_package.__file__).resolve().parent / "templates" / name).read_text(encoding="utf-8")


@pytest.mark.parametrize("name", ["checkout_gateway.jinja2", "checkout_return.jinja2", "button_widget.html", "pay_in_3_widget.html"])
def test_r2_02_templates_keep_no_customer_data_and_read_no_session_cookie(name):
    source = _template(name)
    assert "localStorage.setItem('zenshop_pending_paypal_shipping'" not in source
    assert "localStorage.getItem('zenshop_pending_paypal_shipping')" not in source
    assert "zenshop_customer_token" not in source
    assert "'Authorization'" not in source


def test_r2_02_legacy_pending_data_is_purged_and_redirects_are_checked():
    gateway = _template("checkout_gateway.jinja2")
    assert "localStorage.removeItem('zenshop_pending_paypal_shipping')" in gateway
    for name in ("checkout_gateway.jinja2", "button_widget.html", "pay_in_3_widget.html"):
        source = _template(name)
        assert "isPayPalApproveUrl(" in source and "www.sandbox.paypal.com" in source, name


def test_r2_02_capture_requests_send_only_the_order_id():
    assert "body: JSON.stringify({ paypal_order_id: token })" in _template("checkout_return.jinja2")
    assert "items: items" not in _template("button_widget.html") + _template("pay_in_3_widget.html")


# ---- R2-03: a global cap on concurrent webhook verifications ---------------------------------

def test_r2_03_webhook_answers_503_when_all_verification_slots_are_busy(client):
    from app.plugins.paypal import router

    headers = {
        "PAYPAL-TRANSMISSION-ID": "1", "PAYPAL-TRANSMISSION-TIME": "t", "PAYPAL-CERT-URL": "https://api.paypal.com/c",
        "PAYPAL-AUTH-ALGO": "SHA256withRSA", "PAYPAL-TRANSMISSION-SIG": "s",
    }
    taken = 0
    try:
        while router._webhook_slots.acquire(blocking=False):
            taken += 1
        assert taken == router.MAX_CONCURRENT_WEBHOOK_VERIFICATIONS
        res = client.post("/api/v1/plugins/paypal/webhook", json={"event_type": "X"}, headers=headers)
        assert res.status_code == 503
    finally:
        for _ in range(taken):
            router._webhook_slots.release()


def test_r2_03_signature_check_uses_a_short_timeout():
    assert paypal_service.VERIFY_TIMEOUT_SECONDS <= 5
