"""Guardrail: migrated backoffice views must use the shared UI kit.

Add a view to MIGRATED_VIEWS once it has been moved to ui.modal / ZenUI.api.
"""

import re
from pathlib import Path
from tests.template_source import template_source

TEMPLATES = Path("app/templates")
MIGRATED_VIEWS = [
    "pages.jinja2",
    "users.jinja2",
    "email_templates.jinja2",
    "profile.jinja2",
    "brands.jinja2",
    "categories.jinja2",
    "plugins.jinja2",
    "products.jinja2",
    "login.jinja2",
    "components/template_manager/_modals.jinja2",
    "components/template_manager/_table_view.jinja2",
    "components/template_manager/_js_06_layout_config.jinja2",
    "components/template_manager/_js_09_load_template.jinja2",
    "components/template_manager/_js_10_save_export.jinja2",
    "components/common/_address_modal.jinja2",
    "components/settings/_theme_presets.jinja2",
    "components/sidebar.jinja2",
    "components/common/_tree_node.jinja2",
    "components/menu_item_tree_node.jinja2",
    "dashboard.jinja2",
    "components/topbar.jinja2",
    "storefront/_static_page.jinja2",
    "components/ui/dropdown.jinja2",
]

FORBIDDEN = {
    "fixed inset-0": "hand-rolled modal: use ui.modal / ui.confirm_modal",
    "pendingChanges": "staged mutation: use ZenUI.api.request",
    "fetch(": "raw fetch: use ZenUI.api.request",
    'class="hidden fixed': "hand-rolled overlay: use ui.modal",
}







































def test_legacy_jwts_are_purged_and_not_forwarded_from_local_storage():
    """LOW-01: tokens left in localStorage are purged; no script re-sends them as Bearer."""
    app_dir = TEMPLATES.parent
    session_js = (TEMPLATES / "components/base/_js_session.jinja2").read_text(encoding="utf-8")
    assert "['zenshop_token', 'zenshop_backoffice_token', 'zenshop_customer_token'].forEach" in session_js
    for rel in (
        "plugins/paypal/templates/button_widget.html",
        "plugins/paypal/templates/pay_in_3_widget.html",
        "plugins/paypal/templates/checkout_return.jinja2",
        "plugins/random_quotes/templates/dashboard_widget.jinja2",
        "templates/storefront/scripts/_cart_and_checkout.jinja2",
        "templates/storefront_profile.jinja2",
    ):
        source = (app_dir / rel).read_text(encoding="utf-8")
        assert "localStorage.getItem('zenshop_customer_token')" not in source, rel
        assert "localStorage.getItem('zenshop_backoffice_token')" not in source, rel
