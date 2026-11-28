"""Hook contract of the PayPal plugin. Run inside a ZenShop checkout (copy this repository to app/plugins/paypal)."""

from pathlib import Path

from app.core.plugin_contracts import CheckoutGatewayProvider, PluginSchemaPatchesProvider
from app.plugins.paypal.plugin import PayPalPlugin

PLUGIN_DIR = Path(__file__).resolve().parents[1]


def test_the_plugin_declares_its_button_and_registers_its_flow():
    assert isinstance(PayPalPlugin(), CheckoutGatewayProvider)
    gateway = PayPalPlugin().get_checkout_gateway()
    assert gateway["id"] == "paypal" and gateway["name"] == "PayPal" and gateway["slot"] == "secondary"
    assert 'data-gateway="paypal"' in gateway["button_html"]
    scripts = PayPalPlugin().get_storefront_scripts()
    assert "paypal/templates/checkout_gateway.jinja2" in scripts and scripts == PayPalPlugin().get_storefront_hooks()["storefront_scripts"]
    source = (PLUGIN_DIR / "templates/checkout_gateway.jinja2").read_text(encoding="utf-8")
    assert "ZenShopCheckoutQueue" in source and "/api/v1/plugins/paypal/create-order" in source


def test_the_plugin_declares_its_own_schema_patches():
    from app.db.schema_patches import AddMissingColumns
    plugin = PayPalPlugin()
    assert isinstance(plugin, PluginSchemaPatchesProvider)
    (patch,) = plugin.get_schema_patches()
    assert isinstance(patch, AddMissingColumns) and patch.table == "paypal_transactions"
    assert {c.name for c in patch.columns} == {"base_amount", "base_currency", "exchange_rate"}


def test_webhook_id_comes_from_the_plugin_environment(monkeypatch):
    from app.plugins.paypal import env
    monkeypatch.setenv("PAYPAL_WEBHOOK_ID", "WH-123")
    env._environment.cache_clear()
    try:
        assert env.default_webhook_id() == "WH-123"
    finally:
        env._environment.cache_clear()
