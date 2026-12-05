from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from fastapi import APIRouter
from sqlalchemy.orm import Session
from app.core.i18n import N_
from app.core.plugins import BasePlugin
from app.core.payment_methods import PaymentMethodRule
from app.plugins.paypal.router import router as paypal_api_router
from app.plugins.paypal.service import PayPalClient, paypal_client_from_settings
from app.plugins.paypal.models import PayPalTransactionORM


_PAY_IN_3_TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "pay_in_3_widget.html"
_BUTTON_TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "button_widget.html"
_CHECKOUT_BUTTON_TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "checkout_button.html"
# wallet_processor: browser side of Google Pay charged by PayPal (core contract app.core.wallets, "sdk" flow).
_STOREFRONT_SCRIPTS = [
    "paypal/templates/checkout_gateway.jinja2", "paypal/templates/checkout_return.jinja2",
    "paypal/templates/wallet_processor.jinja2",
]


def _load_pay_in_3_widget_content() -> str:
    if _PAY_IN_3_TEMPLATE_PATH.exists():
        return _PAY_IN_3_TEMPLATE_PATH.read_text(encoding="utf-8")
    return ""


def _load_button_widget_content() -> str:
    if _BUTTON_TEMPLATE_PATH.exists():
        return _BUTTON_TEMPLATE_PATH.read_text(encoding="utf-8")
    return ""


def _load_store_settings(session: Optional[Session]) -> Any:
    """Default settings loader: through ``session`` when given, else in a short unit of work."""
    if session is not None:
        from app.services.store_settings import store_settings_for
        return store_settings_for(session).get_or_create_settings()
    from app.core.collaborators import load_store_settings
    return load_store_settings()


class PayPalPlugin(BasePlugin):
    """PayPal integration plugin providing real sandbox/production checkout and Pay in 3 installments."""

    id = "paypal"
    name = "PayPal Payments"
    version = "1.4.1"
    description = "Official PayPal integration with Sandbox and Production support (single payment and Pay in 3); processes Google Pay for the Google Pay plugin."
    author = "ZenShop Team"
    provides_payment_method = True

    def get_models(self) -> List[Any]:
        """Return list of SQLAlchemy ORM models provided by PayPal plugin."""
        return [PayPalTransactionORM]

    def get_schema_patches(self) -> List[Any]:
        """Columns added to paypal_transactions after release (base-currency total next to the charged amount)."""
        from app.db.schema_patches import AddMissingColumns, Column
        return [AddMissingColumns("paypal_transactions", [
            Column("base_amount", "FLOAT NULL"),
            Column("base_currency", "VARCHAR(3) NULL"),
            Column("exchange_rate", "FLOAT NULL"),
        ])]

    def get_api_router(self) -> Optional[APIRouter]:
        """Expose PayPal REST API endpoints under /api/v1/plugins/paypal."""
        return paypal_api_router

    def get_extra_settings_schema(self) -> List[Dict[str, Any]]:
        return [
            {
                "key": "paypal_client_id",
                "label": N_("PayPal Client ID"),
                "type": "text",
                "default": "",
                "description": N_("Client ID of the PayPal Developer application (Sandbox or Live)."),
            },
            {
                "key": "paypal_secret_key",
                "label": N_("PayPal Secret Key"),
                "type": "password",
                "default": "",
                "description": N_("Secret Key of the PayPal application for OAuth2 authentication."),
            },
            {
                "key": "paypal_webhook_id",
                "label": N_("PayPal Webhook ID"),
                "type": "text",
                "default": "",
                "description": N_("Webhook ID configured in the PayPal developer dashboard."),
            },
            {
                "key": "paypal_environment",
                "label": N_("PayPal Environment (sandbox/production)"),
                "type": "text",
                "default": "sandbox",
                "description": N_("'sandbox' for testing or 'production' for real charges. Any other value disables PayPal; a production store never accepts sandbox payments."),
            },
            {
                "key": "paypal_capture_on_shipment",
                "label": N_("Capture the payment when the order ships"),
                "type": "boolean",
                "default": False,
                "description": N_("Off: the payment is taken at checkout. On: PayPal only holds the money and the order's shipment takes it (cancelling the order releases it). PayPal guarantees a held payment for 3 days and can still capture it for up to 29 days if the buyer's funds are available. Pay in 3 is always taken at once."),
            },
        ]

    def __init__(self, settings_loader: Optional[Callable[[Optional[Session]], Any]] = None):
        """``settings_loader(session)`` returns the store settings (``session`` None: its own short unit of work)."""
        super().__init__()
        self._settings_loader = settings_loader or _load_store_settings

    def _create_paypal_client(self, session: Optional[Session] = None) -> PayPalClient:
        """Helper factory returning PayPalClient initialized with current store settings."""
        return paypal_client_from_settings(self._settings_loader(session))

    def get_refund_gateway(self, session: Session) -> Optional[Any]:
        """Refunds of the orders PayPal took (core contract ``RefundGatewayProvider``); None until configured."""
        from app.plugins.paypal.refunds import PayPalRefundGateway
        from app.plugins.paypal.repository import PayPalTransactionRepository

        client = self._create_paypal_client(session)
        return PayPalRefundGateway(client, PayPalTransactionRepository(session)) if client.is_configured else None

    def get_capture_gateway(self, session: Session) -> Optional[Any]:
        """Capture and release of the authorized payments (core contract ``PaymentCaptureProvider``).

        Available whenever PayPal is configured, even with the setting off: a payment held earlier must
        still be captured or released.
        """
        from app.plugins.paypal.captures import PayPalCaptureGateway
        from app.plugins.paypal.repository import PayPalTransactionRepository

        client = self._create_paypal_client(session)
        return PayPalCaptureGateway(client, PayPalTransactionRepository(session)) if client.is_configured else None

    def get_custom_layout_widgets(self) -> List[Dict[str, Any]]:
        return [
            {
                "type": "plugin_widget",
                "plugin_id": "paypal",
                "widget_id": "paypal_button_widget",
                "title": N_("PayPal Checkout Button"),
                "description": N_("Official PayPal button for single or instant checkout"),
                "icon": "ti ti-brand-paypal",
                "grapesjs_block": {
                    "id": "zenshop-plugin-paypal",
                    "label": N_("PayPal Button"),
                    "category": "ZenShop Widgets",
                    "content": _load_button_widget_content(),
                    "attributes": {"class": "gjs-block-custom"},
                },
            },
            {
                "type": "plugin_widget",
                "plugin_id": "paypal",
                "widget_id": "paypal_pay_in_3_widget",
                "title": N_("PayPal Pay in 3"),
                "description": N_("Show interest-free Pay in 3 installments with PayPal"),
                "icon": "ti ti-calendar-stats",
                "grapesjs_block": {
                    "id": "zenshop-plugin-paypal-pay-in-3",
                    "label": N_("PayPal Pay in 3"),
                    "category": "ZenShop Widgets",
                    "content": _load_pay_in_3_widget_content(),
                    "attributes": {"class": "gjs-block-custom"},
                },
            }
        ]

    def get_payment_method_rules(self) -> List[PaymentMethodRule]:
        """PayPal orders ("PayPal", "PayPal (3 rate)") are created only by the verified capture flow."""
        return [PaymentMethodRule(aliases=("paypal",), match_substring=True, requires_verified_capture=True)]

    def get_checkout_gateway(self) -> Dict[str, Any]:
        """The PayPal button of the storefront checkout (the client flow is registered by checkout_gateway.jinja2)."""
        return {
            "id": self.id,
            "name": "PayPal",
            "slot": "secondary",
            "button_html": _CHECKOUT_BUTTON_TEMPLATE_PATH.read_text(encoding="utf-8") if _CHECKOUT_BUTTON_TEMPLATE_PATH.exists() else "",
        }

    def get_wallet_processor(self, settings: Dict[str, Any]) -> Optional[Any]:
        """Charges Google Pay through the PayPal JS SDK (core contract ``app.core.wallets``); None until configured."""
        from app.core.config import settings as app_settings
        from app.plugins.paypal.env import simulation_allowed
        from app.plugins.paypal.wallet import paypal_wallet_processor
        return paypal_wallet_processor(settings, allow_simulation=simulation_allowed(app_settings))

    def get_storefront_csp_sources(self) -> Dict[str, List[str]]:
        """PayPal JS SDK (googlepay component), loaded only when Google Pay is charged by PayPal."""
        return {
            "script-src": ["https://www.paypal.com"],
            "frame-src": ["https://www.paypal.com"],
            "connect-src": ["https://www.paypal.com"],
        }

    def get_storefront_scripts(self) -> List[str]:
        """Checkout flow registration and the return callback of the PayPal approval page."""
        return list(_STOREFRONT_SCRIPTS)

    def get_storefront_hooks(self) -> Dict[str, List[str]]:
        """Hook into storefront extension points."""
        return {"storefront_scripts": list(_STOREFRONT_SCRIPTS)}

    def user_deletion_blockers(self, user_id: int, session: Session) -> List[str]:
        """Refuse to delete a customer whose PayPal payment was taken but has neither an order nor a refund."""
        from app.plugins.paypal.repository import PayPalTransactionRepository

        pending = PayPalTransactionRepository(session).unsettled_of_user(user_id)
        return [
            f"PayPal payment {tx.capture_id or tx.paypal_order_id} ({tx.status}) has no order and must be refunded first"
            for tx in pending
        ]

    def removal_blockers(self, session: Session) -> List[str]:
        """Refuse to disable or uninstall PayPal while payments depend on it (core contract ``PluginRemovalGuard``).

        Disabled, its confirmations and webhooks stop answering; uninstalled, its table (the only record of the
        payment in ZenShop) is dropped. Money taken without an order would be neither completed nor refunded.
        """
        from app.plugins.paypal.repository import PayPalTransactionRepository

        repo = PayPalTransactionRepository(session)
        reasons = [
            f"PayPal payment {tx.capture_id or tx.paypal_order_id} ({tx.status}) has no order and must be completed or refunded first"
            for tx in repo.unsettled()
        ]
        held = len(repo.awaiting_capture())
        if held:
            reasons.append(f"{held} PayPal payment(s) are only authorized: their orders must ship (capture) or be cancelled (release) first")
        in_progress = len(repo.in_progress())
        if in_progress:
            reasons.append(f"{in_progress} PayPal payment(s) started in the last hours may still be completed by the customer")
        return reasons

    def on_user_delete(self, user_id: int, session: Session) -> None:
        """Drop the deleted customer's PayPal sessions (and their PII) where the DB did not cascade."""
        from app.plugins.paypal.repository import PayPalTransactionRepository

        repo = PayPalTransactionRepository(session)
        try:
            repo.delete_of_user(user_id)
            repo.commit()
        except Exception:
            repo.rollback()
            raise
