"""Regression tests for security assessment fixes (2026-11-14)."""

import io
import zipfile
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.core.exceptions import AuthenticationFailedError, BusinessRuleViolationError, DomainValidationError
from app.core.rate_limit import get_client_ip
from app.core.rate_limit_backends import MemoryRateLimitBackend
from app.core.security.crypto import decrypt_field, encrypt_field
from app.core.security.sanitize import sanitize_custom_css
from app.plugins.paypal.errors import PayPalCheckoutError
from app.services.layout_html import replace_default_widget
from app.services.plugin_archive import ZipArchiveSafeExtractor
from app.services.plugin_sandbox import PluginSourceSandbox
from app.services.storefront_template import StorefrontTemplateService




















def test_paypal_capture_prevalidates_stock_before_charging():
    from app.plugins.paypal.checkout import PayPalCheckoutService
    from app.plugins.paypal.schemas import CapturePayPalOrderRequest

    tx = SimpleNamespace(
        paypal_order_id="PP-123",
        user_id=7,
        order_id=None,
        capture_id=None,
        cart_items=[{"product_id": 1, "variant_id": 2, "size_value": None, "quantity": 5}],
        discount_codes=[],
        amount=50.0,
        currency="EUR",
    )
    tx_repo = MagicMock()
    tx_repo.get_by_paypal_order_id.return_value = tx
    client = MagicMock()
    client.is_configured = True
    quoter = MagicMock()
    quoter.quote.side_effect = BusinessRuleViolationError("Insufficient stock")

    svc = PayPalCheckoutService(
        client=client,
        transactions=tx_repo,
        quoter=quoter,
        finalizer=MagicMock(),
        currency="EUR",
        allow_simulation=False,
    )
    req = CapturePayPalOrderRequest(paypal_order_id="PP-123")
    user = SimpleNamespace(id=7)

    with pytest.raises(PayPalCheckoutError, match="Insufficient stock"):
        svc.capture_order(req, user)
    client.capture_order.assert_not_called()



