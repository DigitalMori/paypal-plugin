"""PayPal as a wallet processor (``app.core.wallets.IWalletProcessor``, "sdk" flow): Google Pay through PayPal.

Flow (PayPal "Integrate Google Pay with JS SDK"):
1. ``client_config``: amount and currency priced by the core, plus the JS SDK parameters;
2. browser: ``paypal.Googlepay().config()`` gives the Google Pay payment methods and merchant data;
3. ``start`` (no token): a PayPal order (intent CAPTURE) for the server-side amount -> ``REQUIRES_ACTION``;
4. browser: ``paypal.Googlepay().confirmOrder({orderId, paymentMethodData})``, plus ``initiatePayerAction``
   when PayPal asks for 3-D Secure (``PAYER_ACTION_REQUIRED``);
5. ``confirm``: re-check stock and discounts, capture, reconcile amount and currency with the snapshot, place the order once.
"""

import logging
import uuid
from types import SimpleNamespace
from typing import Any, Dict, Optional

from app.core.exceptions import BusinessRuleViolationError, DomainValidationError

from app.core.wallets import FAILED, GOOGLE_PAY, REQUIRES_ACTION, SUCCEEDED, WalletContext, WalletResult
from app.plugins.paypal.checkout import _BaseCurrencyOnly
from app.plugins.paypal.errors import PayPalCheckoutError
from app.plugins.paypal.finalizer import (
    NOT_COMPLETABLE_MESSAGE,
    SIMULATED_CAPTURE_PREFIX,
    TERMINAL_NON_COMPLETABLE_STATUSES,
    PayPalOrderFinalizer,
)
from app.plugins.paypal.models import PayPalTransactionORM
from app.plugins.paypal.reconciliation import capture_from_order, is_already_captured_error, verify_capture
from app.plugins.paypal.repository import PayPalTransactionRepository, redact_stale_pii_periodically
from app.plugins.paypal.service import (
    PAYPAL_CURRENCIES,
    PAYPAL_DECIMALS,
    PayPalAPIError,
    PayPalClient,
    build_paypal_client,
    format_paypal_amount,
    minimum_charge,
    sanitize_paypal_error,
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
        charges = getattr(ctx, "charges", None) or _BaseCurrencyOnly(getattr(ctx, "store_currency", "EUR"))
        charge = charges.charge(quote.total, getattr(request, "currency", None), PAYPAL_CURRENCIES, PAYPAL_DECIMALS)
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
        if not getattr(ctx.user, "id", None):
            raise PayPalCheckoutError("Authentication required to complete the payment.")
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
                logger.warning("PayPal wallet order refused: %s (details: %s)", exc, sanitize_paypal_error(exc.details))
                raise PayPalCheckoutError("Unable to start the Google Pay payment. Please try again later.")
            order_id = created.get("id")
            if not order_id:
                raise PayPalCheckoutError("Invalid response from the payment provider.")
        transactions = PayPalTransactionRepository(ctx.session)
        redact_stale_pii_periodically(transactions)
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
        user_id = getattr(ctx.user, "id", None)
        if tx is None or tx.user_id is None or not user_id or tx.user_id != user_id:
            raise PayPalCheckoutError("PayPal payment session not found.")
        if tx.status in TERMINAL_NON_COMPLETABLE_STATUSES:
            raise PayPalCheckoutError(NOT_COMPLETABLE_MESSAGE)
        if tx.order_id:
            return WalletResult(SUCCEEDED, reference=reference, order_id=tx.order_id,
                                order_number=getattr(tx.order, "order_number", None))
        if not tx.capture_id:
            if reference.startswith(SIMULATED_ORDER_PREFIX):
                # A simulated session created while simulation was on never settles once it is off.
                if not self._simulate:
                    raise PayPalCheckoutError("Simulated payments are not enabled in the current environment.")
                capture_id = f"{SIMULATED_CAPTURE_PREFIX}{reference}"
            else:
                # Stock or a discount may have run out since the sheet opened: check before taking the money,
                # as the PayPal checkout does, instead of charging and refunding.
                self._revalidate(tx, ctx)
                capture = capture_from_order(self._capture(reference))
                if capture is None:
                    return WalletResult(FAILED, reference=reference, message="The Google Pay payment was not completed.")
                capture_id = verify_capture(capture, tx)
            tx = self._finalizer(ctx).record_capture(tx, capture_id)
        order = self._finalizer(ctx).finalize_captured_transaction(tx, ctx.user)
        return WalletResult(SUCCEEDED, reference=reference, order_id=order.id, order_number=order.order_number)

    @staticmethod
    def _revalidate(tx: PayPalTransactionORM, ctx: WalletContext) -> None:
        """Price the snapshot again (stock, discount eligibility); raises when it can no longer be sold."""
        saved = tx.shipping_info or {}
        request = SimpleNamespace(
            items=[
                SimpleNamespace(product_id=i["product_id"], variant_id=i.get("variant_id"),
                                size_value=i.get("size_value"), quantity=i["quantity"])
                for i in tx.cart_items or []
            ],
            discount_codes=tx.discount_codes or None,
            delivery_method=saved.get("delivery_method"),
            shipping_country=saved.get("shipping_country"),
            billing_country=saved.get("billing_country"),
            shipping_postal_code=saved.get("shipping_postal_code"),
        )
        try:
            ctx.quote(request)
        except (DomainValidationError, BusinessRuleViolationError) as exc:
            raise PayPalCheckoutError(str(exc)) from exc

    def _capture(self, order_id: str) -> Dict[str, Any]:
        try:
            return self._client.capture_order(order_id)
        except PayPalAPIError as exc:
            if is_already_captured_error(exc):  # a retry after a lost response
                return self._client.get_order_details(order_id)
            logger.warning("PayPal capture of wallet order %s failed: %s (details: %s)", order_id, exc, sanitize_paypal_error(exc.details))
            raise PayPalCheckoutError("The Google Pay payment was not completed.")

    def _finalizer(self, ctx: WalletContext) -> PayPalOrderFinalizer:
        from app.core.collaborators import order_repository_for

        orders = order_repository_for(ctx.session)
        return PayPalOrderFinalizer(
            transactions=PayPalTransactionRepository(ctx.session), orders=ctx.orders, order_lookup=orders.get,
            order_by_payment_reference=orders.find_by_payment_reference, environment=self._client.environment,
            refund_capture=lambda capture_id: self._client.refund_capture(capture_id, request_id=f"auto_refund_{capture_id}"),
            allow_simulation=self._simulate,
        )


def paypal_wallet_processor(settings: Dict[str, Any], allow_simulation: bool) -> Optional[PayPalWalletProcessor]:
    """The processor for the decrypted store ``settings``; None while PayPal is not configured (outside simulation)."""
    client = build_paypal_client(settings)
    if not client.is_configured and not allow_simulation:
        return None
    return PayPalWalletProcessor(client, allow_simulation=allow_simulation)
