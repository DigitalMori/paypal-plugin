"""PayPal as a wallet processor (``app.core.wallets.IWalletProcessor``, "sdk" flow): Google Pay through PayPal.

Flow (PayPal "Integrate Google Pay with JS SDK"):
1. ``client_config``: amount and currency priced by the core, plus the JS SDK parameters;
2. browser: ``paypal.Googlepay().config()`` gives the Google Pay payment methods and merchant data;
3. ``start`` (no token): a PayPal order (intent CAPTURE) for the server-side amount -> ``REQUIRES_ACTION``;
4. browser: ``paypal.Googlepay().confirmOrder({orderId, paymentMethodData})``, plus ``initiatePayerAction``
   when PayPal asks for 3-D Secure (``PAYER_ACTION_REQUIRED``);
5. ``confirm``: capture, reconcile amount and currency with the snapshot, place the order once.
"""

import logging
import uuid
from typing import Any, Dict, Optional

from app.core.wallets import FAILED, GOOGLE_PAY, REQUIRES_ACTION, SUCCEEDED, WalletContext, WalletResult
from app.plugins.paypal.errors import PayPalCheckoutError
from app.plugins.paypal.finalizer import SIMULATED_CAPTURE_PREFIX, PayPalOrderFinalizer
from app.plugins.paypal.models import PayPalTransactionORM
from app.plugins.paypal.reconciliation import capture_from_order, is_already_captured_error, verify_capture
from app.plugins.paypal.repository import PayPalTransactionRepository
from app.plugins.paypal.service import (
    PAYPAL_CURRENCIES,
    PAYPAL_DECIMALS,
    PayPalAPIError,
    PayPalClient,
    format_paypal_amount,
    minimum_charge,
)
from app.services.checkout.payment_session import SHIPPING_FIELDS

logger = logging.getLogger(__name__)

SIMULATED_ORDER_PREFIX = "SIMGP"


class PayPalWalletProcessor:
    processor_id = "paypal"
    display_name = "PayPal"

    def __init__(self, client: PayPalClient, allow_simulation: bool = False):
        self._client = client
        self._simulate = not client.is_configured and allow_simulation

    def supports(self, wallet: str) -> bool:
        return wallet == GOOGLE_PAY

    def _charge(self, request: Any, ctx: WalletContext):
        quote = ctx.quote(request)
        charge = ctx.charges.charge(quote.total, getattr(request, "currency", None), PAYPAL_CURRENCIES, PAYPAL_DECIMALS)
        if charge.amount < minimum_charge(charge.currency):
            raise PayPalCheckoutError("The order total is below the minimum amount accepted by PayPal.")
        return quote, charge

    def client_config(self, wallet: str, request: Any, ctx: WalletContext) -> Dict[str, Any]:
        _quote, charge = self._charge(request, ctx)
        return {
            "flow": "sdk",
            "amount": format_paypal_amount(charge.amount, charge.currency),
            "currency": charge.currency,
            "country_code": ctx.store_country,
            "sdk": {"client_id": self._client.client_id, "currency": charge.currency, "components": "googlepay"},
            "simulated": self._simulate,
        }

    def start(self, wallet: str, token: str, request: Any, ctx: WalletContext) -> WalletResult:
        quote, charge = self._charge(request, ctx)
        if self._simulate:
            order_id = f"{SIMULATED_ORDER_PREFIX}{uuid.uuid4().hex[:16].upper()}"
        else:
            try:
                created = self._client.create_wallet_order(
                    charge.amount, charge.currency, reference_id=f"GP-{uuid.uuid4().hex[:12]}",
                    description=f"{ctx.store_name} order",
                )
            except PayPalAPIError as exc:
                logger.warning("PayPal wallet order refused: %s (status %s)", exc, exc.status_code)
                raise PayPalCheckoutError("Unable to start the Google Pay payment. Please try again later.")
            order_id = created.get("id")
            if not order_id:
                raise PayPalCheckoutError("Invalid response from the payment provider.")
        transactions = PayPalTransactionRepository(ctx.session)
        transactions.add(PayPalTransactionORM(
            paypal_order_id=order_id, user_id=ctx.user.id,
            amount=float(charge.amount), currency=charge.currency,
            base_amount=float(charge.base_amount), base_currency=charge.base_currency,
            exchange_rate=float(charge.exchange_rate), status="CREATED",
            cart_items=[line.snapshot() for line in quote.lines],
            shipping_info={**request.model_dump(mode="json", include=set(SHIPPING_FIELDS)), "wallet": wallet},
            discount_codes=getattr(request, "discount_codes", None) or [],
            customer_notes=getattr(request, "customer_notes", None),
        ))
        transactions.commit()
        if self._simulate:
            return self.confirm(wallet, order_id, ctx)
        return WalletResult(REQUIRES_ACTION, reference=order_id, client_action={"type": "paypal_google_pay", "order_id": order_id})

    def confirm(self, wallet: str, reference: str, ctx: WalletContext) -> WalletResult:
        transactions = PayPalTransactionRepository(ctx.session)
        tx = transactions.get_by_paypal_order_id(reference)
        if tx is None or tx.user_id != ctx.user.id:
            raise PayPalCheckoutError("PayPal payment session not found.")
        if tx.order_id:
            return WalletResult(SUCCEEDED, reference=reference, order_id=tx.order_id,
                                order_number=getattr(tx.order, "order_number", None))
        if not tx.capture_id:
            if reference.startswith(SIMULATED_ORDER_PREFIX):
                capture_id = f"{SIMULATED_CAPTURE_PREFIX}{reference}"
            else:
                capture = capture_from_order(self._capture(reference))
                if capture is None:
                    return WalletResult(FAILED, reference=reference, message="The Google Pay payment was not completed.")
                capture_id = verify_capture(capture, tx)
            tx = self._finalizer(ctx).record_capture(tx, capture_id)
        order = self._finalizer(ctx).finalize_captured_transaction(tx, ctx.user)
        return WalletResult(SUCCEEDED, reference=reference, order_id=order.id, order_number=order.order_number)

    def _capture(self, order_id: str) -> Dict[str, Any]:
        try:
            return self._client.capture_order(order_id)
        except PayPalAPIError as exc:
            if is_already_captured_error(exc):  # a retry after a lost response
                return self._client.get_order_details(order_id)
            logger.warning("PayPal capture of wallet order %s failed: %s (status %s)", order_id, exc, exc.status_code)
            raise PayPalCheckoutError("The Google Pay payment was not completed.")

    def _finalizer(self, ctx: WalletContext) -> PayPalOrderFinalizer:
        from app.core.collaborators import order_repository_for

        orders = order_repository_for(ctx.session)
        return PayPalOrderFinalizer(
            transactions=PayPalTransactionRepository(ctx.session), orders=ctx.orders, order_lookup=orders.get,
            order_by_payment_reference=orders.find_by_payment_reference, environment=self._client.environment,
        )


def paypal_wallet_processor(settings: Dict[str, Any], allow_simulation: bool) -> Optional[PayPalWalletProcessor]:
    """The processor for the decrypted store ``settings``; None while PayPal is not configured (outside simulation)."""
    client = PayPalClient(
        client_id=str(settings.get("paypal_client_id") or ""),
        secret_key=str(settings.get("paypal_secret_key") or ""),
        environment=str(settings.get("paypal_environment") or "sandbox"),
    )
    if not client.is_configured and not allow_simulation:
        return None
    return PayPalWalletProcessor(client, allow_simulation=allow_simulation)
