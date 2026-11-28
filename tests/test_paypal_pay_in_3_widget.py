import pytest
from pathlib import Path
from app.core.plugins import plugin_manager
from app.plugins.paypal.plugin import PayPalPlugin, _PAY_IN_3_TEMPLATE_PATH


def test_paypal_pay_in_3_template_exists_and_is_self_contained():
    """Verify that the widget HTML and script are 100% inside the paypal plugin folder."""
    assert _PAY_IN_3_TEMPLATE_PATH.exists()
    content = _PAY_IN_3_TEMPLATE_PATH.read_text(encoding="utf-8")
    assert len(content) > 0
    # Widget container attributes
    assert 'data-widget="plugin-widget"' in content
    assert 'data-plugin="paypal"' in content
    assert 'data-widget-id="paypal_pay_in_3_widget"' in content
    assert 'zenshop-paypal-pay-in-3' in content
    # Rate and eligibility text
    assert 'zenshop-pay3-amount' in content
    assert '0% APR' in content
    assert 'data-action="paypal-pay3-info"' in content
    # Self-contained logic: calculation, reactivity, modal
    assert '<script>' in content
    assert 'zenshop-paypal-pay3-modal' in content
    assert 'initPaypalPay3Widgets' in content


def test_paypal_plugin_registers_pay_in_3_custom_layout_widget():
    """Verify that PayPalPlugin exposes paypal_pay_in_3_widget in get_custom_layout_widgets."""
    plugin = PayPalPlugin()
    widgets = plugin.get_custom_layout_widgets()
    assert len(widgets) >= 2

    pay3_widget = next((w for w in widgets if w.get("widget_id") == "paypal_pay_in_3_widget"), None)
    assert pay3_widget is not None
    assert pay3_widget["plugin_id"] == "paypal"
    assert pay3_widget["type"] == "plugin_widget"
    assert pay3_widget["title"] == "PayPal Pay in 3"
    assert pay3_widget["icon"] == "ti ti-calendar-stats"

    block = pay3_widget.get("grapesjs_block")
    assert block is not None
    assert block["id"] == "zenshop-plugin-paypal-pay-in-3"
    assert block["label"] == "PayPal Pay in 3"
    assert block["category"] == "ZenShop Widgets"
    assert "data-widget-id=\"paypal_pay_in_3_widget\"" in block["content"]
    assert "<script>" in block["content"]


def test_paypal_pay_in_3_toggles_with_plugin_manager():
    """Verify that pay_in_3 widget appears when paypal is active and disappears when deactivated."""
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        plugin_manager.toggle("paypal", True, db)
        widgets = plugin_manager.get_custom_layout_widgets(session=db)
        widget_ids = [w.get("widget_id") for w in widgets]
        assert "paypal_pay_in_3_widget" in widget_ids
        assert "paypal_button_widget" in widget_ids

        plugin_manager.toggle("paypal", False, db)
        widgets_disabled = plugin_manager.get_custom_layout_widgets(session=db)
        widget_ids_disabled = [w.get("widget_id") for w in widgets_disabled]
        assert "paypal_pay_in_3_widget" not in widget_ids_disabled
        assert "paypal_button_widget" not in widget_ids_disabled
    finally:
        plugin_manager.toggle("paypal", True, db)
        db.close()
