from app.core.i18n import N_
from typing import List, Dict, Any, Optional
from fastapi import APIRouter
from sqlalchemy.orm import Session
from app.core.plugins import BasePlugin


class PayPalPlugin(BasePlugin):
    """PayPal integration plugin providing a PayPal checkout widget."""

    id = "paypal"
    name = "PayPal Payments"
    version = "1.0.0"
    description = "Integrates PayPal payment widget for the storefront."
    author = "ZenShop Team"

    def get_extra_settings_schema(self) -> List[Dict[str, Any]]:
        return [
            {
                "key": "paypal_client_id",
                "label": N_("PayPal Client ID"),
                "type": "text",
                "default": "",
                "description": N_("Enter your PayPal Client ID for API authentication."),
            },
            {
                "key": "paypal_secret_key",
                "label": N_("PayPal Secret Key"),
                "type": "text",
                "default": "",
                "description": N_("Enter your PayPal Secret Key."),
            },
            {
                "key": "paypal_environment",
                "label": N_("PayPal Environment (sandbox/production)"),
                "type": "text",
                "default": "sandbox",
                "description": N_("Set to 'sandbox' for testing or 'production' for live payments."),
            }
        ]

    def get_custom_layout_widgets(self) -> List[Dict[str, Any]]:
        return [
            {
                "type": "plugin_widget",
                "plugin_id": "paypal",
                "widget_id": "paypal_button_widget",
                "title": N_("PayPal Checkout Button"),
                "description": N_("Displays a PayPal checkout button"),
                "icon": "ti ti-brand-paypal",
                "grapesjs_block": {
                    "id": "zenshop-plugin-paypal",
                    "label": N_("PayPal Button"),
                    "category": "ZenShop Widgets",
                    "content": """
                        <div class="zenshop-dynamic-widget w-full my-4" data-widget="plugin-widget" data-zenshop-widget="plugin-widget" data-plugin="paypal">
                            <button type="button" onclick="alert('PayPal Payment Successful! (Simulation)'); localStorage.removeItem('zenshop_cart'); window.dispatchEvent(new Event('zenshop:cart-updated')); window.location.href='/';" class="w-full py-3.5 bg-[#FFC439] text-[#003087] font-black text-sm hover:bg-[#FFD15C] shadow-lg shadow-[#FFC439]/20 flex items-center justify-center gap-2 rounded-md transition-all active:scale-[0.98]">
                                <i class="ti ti-brand-paypal text-xl"></i>
                                Paga con PayPal
                            </button>
                        </div>
                    """,
                    "attributes": {"class": "gjs-block-custom"},
                },
            }
        ]

    def on_enable(self, session: Session) -> None:
        pass
