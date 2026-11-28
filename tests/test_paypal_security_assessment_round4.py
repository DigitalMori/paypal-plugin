"""Round 4 security assessment regression tests."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.exceptions import DomainValidationError
from app.plugins.paypal.schemas import CapturePayPalOrderRequest, CreatePayPalOrderRequest
from app.schemas.order import CreateOrderItemPayload, CreateOrderPayload
from app.services.plugin_sandbox import PluginSourceSandbox






def test_paypal_order_id_rejects_path_traversal():
    for bad_id in ("../v1/oauth2/token", "ORDER?foo=bar", "ORDER#frag", "ORDER/capture", ""):
        with pytest.raises(ValidationError):
            CapturePayPalOrderRequest(paypal_order_id=bad_id)

    valid = CapturePayPalOrderRequest(paypal_order_id="5O190127TN364715T")
    assert valid.paypal_order_id == "5O190127TN364715T"


def test_paypal_create_order_bounds():
    with pytest.raises(ValidationError):
        CreatePayPalOrderRequest(amount=-1.0)
    with pytest.raises(ValidationError):
        CreatePayPalOrderRequest(items=[CreateOrderItemPayload(product_id=1, quantity=1)] * 201)




