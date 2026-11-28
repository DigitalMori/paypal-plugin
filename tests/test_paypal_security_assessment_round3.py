"""Security regression tests for Round 3 security assessment findings."""

import ipaddress
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import zipfile

import pytest
from fastapi.testclient import TestClient

from app.core.exceptions import DomainValidationError
from app.core.security.ssrf import is_ip_private_or_reserved, is_private_hostname
from app.main import app












def test_paypal_finalizer_ignores_client_discount_codes_fallback():
    from app.plugins.paypal.finalizer import PayPalOrderFinalizer

    finalizer = PayPalOrderFinalizer(
        transactions=MagicMock(),
        orders=MagicMock(),
        order_lookup=MagicMock(),
        order_by_payment_reference=MagicMock(),
        environment="sandbox",
    )
    tx = SimpleNamespace(
        cart_items=[{"product_id": 1, "quantity": 1, "variant_id": None, "variant_name": None, "size_value": None}],
        capture_id="CAP-123",
        customer_notes="",
        shipping_info={"shipping_address": "Via Roma 1"},
        discount_codes=[],
        is_pay_in_3=False,
        payment_method="paypal",
    )
    fallback = SimpleNamespace(discount_codes=["SECRET50"], customer_notes=None, payment_method="paypal")
    payload = finalizer._order_payload(tx, fallback)
    assert payload.discount_codes is None


def test_paypal_gateway_verify_webhook_requires_headers_in_prod():
    from app.plugins.paypal.gateway import PayPalPaymentGateway

    mock_client = MagicMock()
    mock_client._is_test_env.return_value = False
    mock_client.webhook_id = "WH-123"
    gateway = PayPalPaymentGateway(client_factory=lambda: mock_client)
    with pytest.raises(ValueError, match="transmission headers"):
        gateway.verify_webhook(b'{"id":"evt_1"}', "raw-sig-without-headers")




def test_plugin_archive_blocks_overwriting_builtin_plugin(tmp_path):
    from app.services.plugin_archive import ZipArchiveSafeExtractor

    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("paypal/plugin.py", "class P: pass\n")
        zf.writestr("paypal/manifest.json", '{"id": "paypal", "name": "PayPal", "version": "1.0.0"}')
    buf.seek(0)

    plugins_dir = tmp_path / "plugins"
    (plugins_dir / "paypal").mkdir(parents=True)
    extractor = ZipArchiveSafeExtractor(
        sandbox=MagicMock(),
        verifier=MagicMock(),
    )
    with zipfile.ZipFile(buf, "r") as zf:
        with pytest.raises(DomainValidationError, match="Built-in plugin"):
            extractor.extract_safely(zf, "paypal.zip", plugins_dir, verify_signature=False)


