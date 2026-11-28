"""Regression tests for the 4 security assessment fixes."""

import base64
import io
import zipfile
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.core.exceptions import BusinessRuleViolationError, DomainValidationError
from app.services.order_placement import OrderPlacementService
from app.services.plugin_archive import ZipArchiveSafeExtractor
from app.services.stock import StockLine






def test_paypal_webhook_rejects_oversized_payload(client):
    oversized = b"{" + b" " * (1024 * 1024 + 10) + b"}"
    resp = client.post(
        "/api/v1/plugins/paypal/webhook",
        content=oversized,
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 413








def test_rate_limiters_attached_to_discount_redeem_and_paypal_capture():
    from app.core.rate_limit import checkout_limiter, discount_limiter
    from app.plugins.paypal.router import router as paypal_router
    from app.routes.discount_code import router as discount_router

    redeem_deps = {
        dep.dependency
        for route in discount_router.routes
        if getattr(route, "path", "") in ("/redeem", "/redeem-many")
        for dep in getattr(route, "dependencies", [])
    }
    assert discount_limiter in redeem_deps

    capture_deps = {
        dep.dependency
        for route in paypal_router.routes
        if getattr(route, "path", "").endswith("/capture-order")
        for dep in getattr(route, "dependencies", [])
    }
    assert checkout_limiter in capture_deps












