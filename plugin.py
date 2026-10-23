from pathlib import Path
from typing import List, Dict, Any, Optional
from fastapi import APIRouter
from sqlalchemy.orm import Session
from app.core.i18n import N_
from app.core.plugins import BasePlugin
from app.core.payment import payment_registry
from app.plugins.paypal.router import router as paypal_api_router
from app.plugins.paypal.gateway import PayPalPaymentGateway
from app.plugins.paypal.service import PayPalClient
from app.plugins.paypal.models import PayPalTransactionORM


_PAY_IN_3_TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "pay_in_3_widget.html"
_BUTTON_TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "button_widget.html"


def _load_pay_in_3_widget_content() -> str:
    if _PAY_IN_3_TEMPLATE_PATH.exists():
        return _PAY_IN_3_TEMPLATE_PATH.read_text(encoding="utf-8")
    return ""


def _load_button_widget_content() -> str:
    if _BUTTON_TEMPLATE_PATH.exists():
        return _BUTTON_TEMPLATE_PATH.read_text(encoding="utf-8")
    return ""


class PayPalPlugin(BasePlugin):
    """PayPal integration plugin providing real sandbox/production checkout and Pay in 3 installments."""

    id = "paypal"
    name = "PayPal Payments"
    version = "1.1.0"
    description = "Integrazione PayPal ufficiale con supporto Sandbox e Produzione (Pagamento singolo e 3 rate)."
    author = "ZenShop Team"

    def get_models(self) -> List[Any]:
        """Return list of SQLAlchemy ORM models provided by PayPal plugin."""
        return [PayPalTransactionORM]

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
                "description": N_("Client ID dell'applicazione PayPal Developer (Sandbox o Live)."),
            },
            {
                "key": "paypal_secret_key",
                "label": N_("PayPal Secret Key"),
                "type": "text",
                "default": "",
                "description": N_("Secret Key dell'applicazione PayPal per autenticazione OAuth2."),
            },
            {
                "key": "paypal_webhook_id",
                "label": N_("PayPal Webhook ID"),
                "type": "text",
                "default": "",
                "description": N_("ID del Webhook configurato nella dashboard sviluppatori di PayPal."),
            },
            {
                "key": "paypal_environment",
                "label": N_("Ambiente PayPal (sandbox/production)"),
                "type": "text",
                "default": "sandbox",
                "description": N_("Imposta 'sandbox' per test o 'production' per addebiti reali."),
            }
        ]

    def _create_paypal_client(self, session: Optional[Session] = None) -> PayPalClient:
        """Helper factory returning PayPalClient initialized with current store settings."""
        from app.controllers.settings import SettingsController
        from app.db.session import SessionLocal

        close_session = False
        if session is None:
            session = SessionLocal()
            close_session = True
        try:
            settings_ctrl = SettingsController(db=session)
            settings_orm = settings_ctrl.get_or_create_settings()
            extra = settings_orm.extra_settings or {}
            client_id = extra.get("paypal_client_id", "")
            from app.core.security import decrypt_field
            secret_key = decrypt_field(extra.get("paypal_secret_key", "")) or ""
            env = extra.get("paypal_environment", "sandbox")
            webhook_id = extra.get("paypal_webhook_id", "") or ""
            return PayPalClient(
                client_id=client_id,
                secret_key=secret_key,
                environment=env,
                webhook_id=webhook_id,
            )
        finally:
            if close_session:
                session.close()

    def get_custom_layout_widgets(self) -> List[Dict[str, Any]]:
        return [
            {
                "type": "plugin_widget",
                "plugin_id": "paypal",
                "widget_id": "paypal_button_widget",
                "title": N_("PayPal Checkout Button"),
                "description": N_("Pulsante ufficiale PayPal per checkout singolo o immediato"),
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
                "title": N_("PayPal Paga in 3 rate"),
                "description": N_("Mostra la rateizzazione in 3 rate a tasso zero con PayPal"),
                "icon": "ti ti-calendar-stats",
                "grapesjs_block": {
                    "id": "zenshop-plugin-paypal-pay-in-3",
                    "label": N_("PayPal 3 Rate"),
                    "category": "ZenShop Widgets",
                    "content": _load_pay_in_3_widget_content(),
                    "attributes": {"class": "gjs-block-custom"},
                },
            }
        ]

    def get_storefront_scripts(self) -> List[str]:
        """Hook return callback script for PayPal checkout into storefront."""
        return ["paypal/templates/checkout_return.jinja2"]

    def get_storefront_hooks(self) -> Dict[str, List[str]]:
        """Hook into storefront extension points."""
        return {
            "storefront_scripts": ["paypal/templates/checkout_return.jinja2"],
        }

    def on_enable(self, session: Session) -> None:
        """Register PayPal payment gateway adapter upon plugin enable."""
        gateway = PayPalPaymentGateway(client_factory=lambda: self._create_paypal_client(session=session))
        payment_registry.register(gateway)

    def on_disable(self, session: Session) -> None:
        """Unregister PayPal payment gateway adapter upon plugin disable."""
        payment_registry.unregister("paypal")
