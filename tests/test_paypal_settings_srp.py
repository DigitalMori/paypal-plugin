"""SRP/DIP split of SettingsController: shipping and SMTP controllers depend on narrow ports."""

from types import SimpleNamespace
from unittest.mock import MagicMock

from app.controllers.settings import SettingsController
from app.controllers.shipping_settings import (
    DEFAULT_SHIPPING_SETTINGS,
    ShippingSettingsController,
    resolve_shipping_settings,
)
from app.controllers.smtp_settings import SmtpSettingsController
from app.services.shipping import (
    IShippingCostCalculator,
    ShippingCalculationRequest,
    ShippingConfig,
)
from app.services.store_settings import IStoreSettingsProvider


class FakeSettingsProvider:
    """Minimal IStoreSettingsProvider: proves the feature controllers need nothing else."""

    def __init__(self, extra=None):
        self.entity = SimpleNamespace(extra_settings=extra or {}, updated_at=None, store_name="Zen")
        self.saved = 0

    def get_or_create_settings(self):
        return self.entity

    def save_settings(self, settings_orm):
        self.saved += 1


















def test_lower_layers_do_not_import_controllers():
    """DIP: services, plugins' settings access and core depend on ports, not on controllers."""
    import inspect
    import app.core.permissions as permissions
    import app.plugins.paypal.plugin as paypal_plugin
    import app.services.maintenance.renderer as maintenance_renderer
    import app.services.purchasing as purchasing

    for module in (permissions, paypal_plugin, maintenance_renderer, purchasing):
        assert "app.controllers" not in inspect.getsource(module), module.__name__




def test_paypal_client_built_once_from_settings():
    from app.plugins.paypal.service import paypal_client_from_settings

    orm = SimpleNamespace(extra_settings={"paypal_client_id": "cid", "paypal_environment": "production"})
    client = paypal_client_from_settings(orm, default_webhook_id="WH-1")
    assert (client.client_id, client.environment, client.webhook_id) == ("cid", "production", "WH-1")
