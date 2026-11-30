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
    payload = finalizer._order_payload(tx)
    assert payload.discount_codes is None


def test_paypal_no_longer_ships_the_unused_gateway_with_mock_signatures():
    """The PaymentGateway adapter (never called by the core) accepted fixed test signatures: it is gone."""
    import importlib.util

    from app.core.payment import payment_registry
    from app.plugins.paypal.plugin import PayPalPlugin

    assert importlib.util.find_spec("app.plugins.paypal.gateway") is None
    PayPalPlugin(settings_loader=lambda _s: SimpleNamespace(extra_settings={})).on_enable(MagicMock())
    assert payment_registry.get("paypal") is None


def test_plugin_archive_blocks_overwriting_builtin_plugin(tmp_path, monkeypatch):
    import app.core.plugin_loader as plugin_loader_module
    import app.services.plugin_archive as plugin_archive_module
    from app.services.plugin_archive import ZipArchiveSafeExtractor

    # ZenShop ships no plugins: treat PayPal as a built-in one, as a distribution bundling it would.
    monkeypatch.setattr(plugin_loader_module, "BUILTIN_PLUGIN_PACKAGES", frozenset({"paypal"}))
    monkeypatch.setattr(plugin_archive_module, "BUILTIN_PLUGIN_PACKAGES", frozenset({"paypal"}))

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


