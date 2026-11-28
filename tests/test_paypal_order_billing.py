"""Order billing address: copied from shipping unless a different one is given at checkout."""
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.core.exceptions import DomainValidationError
from app.plugins.paypal.finalizer import _delivery_fields
from app.schemas.order import CreateOrderPayload
from app.services.billing import BillingParty, ensure_billing_complete
from tests.conftest import ADMIN_HEADERS, CUSTOMER_HEADERS

ITEM = {"product_id": 1, "quantity": 1}


def _payload(**fields):
    return CreateOrderPayload(items=[ITEM], **fields)












def test_paypal_round_trip_keeps_a_separate_billing_address():
    saved = {"shipping_address": "Via Roma 1", "billing_same_as_shipping": False, "billing_city": "Torino"}
    fields = _delivery_fields(saved, SimpleNamespace(billing_same_as_shipping=True, billing_city="Milano"))
    assert fields["billing_same_as_shipping"] is False and fields["billing_city"] == "Torino"
    assert "billing_name" not in fields
    CreateOrderPayload(items=[ITEM], **fields)  # still a valid payload




# ---- fiscal code snapshot and order emails --------------------------------------



