"""PayPal checkout use cases: start a payment session, capture it, place the order.

Security invariants:
- every session is owned by the authenticated user who started it; it can never be claimed later;
- the charged amount and currency are computed server-side and snapshotted on the transaction: the
  base-currency total comes from the quote, the customer's currency is only a *request* that the
  presentment policy honours with a server-side exchange rate (or falls back to the base currency);
- only a COMPLETED capture whose amount and currency match the snapshot creates an order
  (``reconciliation``), and the order is created at most once (``PayPalOrderFinalizer``), whether the
  browser capture or the webhook gets there first;
- PayPal is asked to capture a session only once: a session already captured is finalized directly;
- order lines and delivery details always come from the snapshot, never from the capture request;
- a refunded, disputed or refund-pending session is never captured nor completed;
- simulated sessions exist only when PayPal is not configured and simulation is explicitly allowed
  (ALLOW_PAYMENT_SIMULATION in a development/test environment);
- provider error details are logged, never returned to the client.
"""

from dataclasses import dataclass
from decimal import Decimal
import inspect
import logging
import time
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Protocol, Tuple

from app.core.currencies import DEFAULT_CURRENCY, normalize_code, quantize
from app.core.delivery_methods import DeliveryMethod
from app.core.exceptions import AuthenticationFailedError, BusinessRuleViolationError, DomainValidationError
from app.plugins.paypal.errors import PayPalCheckoutError, PayPalSessionForbiddenError
from app.plugins.paypal.finalizer import (  # noqa: F401 (IOrderPlacement re-exported for importers)
    _SHIPPING_FIELDS,
    AUTHORIZE_KEY,
    NOT_COMPLETABLE_MESSAGE,
    SIMULATED_CAPTURE_PREFIX,
    STATUS_CAPTURED,
    TERMINAL_NON_COMPLETABLE_STATUSES,
    IOrderPlacement,
    PayPalOrderFinalizer,
    payment_method_for,
)
from app.plugins.paypal.models import PayPalTransactionORM
from app.plugins.paypal.reconciliation import (  # noqa: F401
    AMOUNT_TOLERANCE,
    authorization_from_order,
    capture_from_order,
    is_already_authorized_error,
    is_already_captured_error,
    verify_authorization,
    verify_capture,
)
from app.plugins.paypal.repository import PayPalTransactionRepository, redact_stale_pii_periodically
from app.plugins.paypal.schemas import CapturePayPalOrderRequest, CreatePayPalOrderRequest
from app.plugins.paypal.service import (
    PAYPAL_CURRENCIES,
    PAYPAL_DECIMALS,
    PayPalAPIError,
    PayPalClient,
    minimum_charge,
    sanitize_paypal_error,
)
from app.schemas.user import UserInternal
from app.services.checkout import CheckoutQuote

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ChargeQuote:
    amount: Decimal
    currency: str
    base_amount: Decimal
    base_currency: str
    exchange_rate: Decimal = Decimal("1")

    def as_dict(self) -> Dict[str, Any]:
        return {
            "amount": float(self.amount),
            "currency": self.currency,
            "base_amount": float(self.base_amount),
            "base_currency": self.base_currency,
            "exchange_rate": float(self.exchange_rate),
        }

MINIMUM_CHARGE = 0.01


class ICheckoutQuoter(Protocol):
    def quote(
        self, items: Any, discount_codes: Any = None, user_id: Optional[int] = None,
        delivery_method: DeliveryMethod = DeliveryMethod.SHIPPING,
        shipping_country: Optional[str] = None, billing_country: Optional[str] = None,
        shipping_postal_code: Optional[str] = None,
    ) -> CheckoutQuote: ...


def _supports_kwarg(fn: Any, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
        return name in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    except (TypeError, ValueError):
        return False


class IChargeQuoter(Protocol):
    """Converts the base-currency total into the currency the customer pays in (DIP)."""

    def charge(self, base_amount: Any, requested: Optional[str], accepted: Any = None, decimals: Any = None) -> ChargeQuote: ...


class _BaseCurrencyOnly:
    """Charge quoter without conversion: everything is charged in the store currency."""

    def __init__(self, currency: str = DEFAULT_CURRENCY):
        self._currency = normalize_code(currency) or DEFAULT_CURRENCY

    def charge(self, base_amount: Any, requested: Optional[str] = None, accepted: Any = None, decimals: Any = None) -> ChargeQuote:
        value = quantize(base_amount, self._currency)
        return ChargeQuote(value, self._currency, value, self._currency, Decimal(1))


class PayPalCheckoutService:
    def __init__(
        self,
        client: PayPalClient,
        transactions: PayPalTransactionRepository,
        quoter: ICheckoutQuoter,
        finalizer: PayPalOrderFinalizer,
        currency: str,
        allow_simulation: bool,
        clock: Callable[[], float] = time.time,
        charges: Optional[IChargeQuoter] = None,
        store_name: str = "ZenShop",
        capture_on_shipment: bool = False,
    ):
        self._client = client
        self._transactions = transactions
        self._quoter = quoter
        self._finalizer = finalizer
        # The store base currency; a client-requested currency is honoured only through ``charges``.
        self._currency = (currency or "EUR").upper()
        self._charges: IChargeQuoter = charges or _BaseCurrencyOnly(self._currency)
        self._allow_simulation = allow_simulation
        self._clock = clock
        self._store_name = (store_name or "ZenShop").strip() or "ZenShop"
        self._capture_on_shipment = capture_on_shipment

    # ---- create ------------------------------------------------------------------

    def create_order(
        self,
        request: CreatePayPalOrderRequest,
        user_id: Optional[int],
        return_url: str,
        cancel_url: str,
    ) -> Dict[str, Any]:
        # SECURITY: a session is always bound to its owner; an ownerless one could be claimed by
        # anyone who learns the PayPal order id.
        if not user_id:
            raise AuthenticationFailedError("Authentication required to start a PayPal payment.")
        # The countries decide where the sale is taxed (OSS, exports): the amount charged must carry the
        # same VAT as the order placed after the capture, which reads them from the session.
        quote_kwargs: Dict[str, Any] = {
            "user_id": user_id,
            "delivery_method": DeliveryMethod.coerce(request.delivery_method),
            "shipping_country": request.shipping_country,
            "billing_country": request.billing_country,
        }
        if _supports_kwarg(self._quoter.quote, "shipping_postal_code"):
            quote_kwargs["shipping_postal_code"] = getattr(request, "shipping_postal_code", None)
        quote = self._quoter.quote(request.items or [], request.discount_codes, **quote_kwargs)
        charge = self._charges.charge(quote.total, request.currency, PAYPAL_CURRENCIES, PAYPAL_DECIMALS)
        amount = float(max(charge.amount, minimum_charge(charge.currency)))
        if isinstance(self._transactions, PayPalTransactionRepository):
            redact_stale_pii_periodically(self._transactions)
        # Pay in 3 needs the money at once; wallets have their own flow.
        authorize_only = self._capture_on_shipment and not request.is_pay_in_3
        order_id, order_status, links, approve_url, simulated = self._start_provider_order(
            amount, charge.currency, request, return_url, cancel_url, authorize_only=authorize_only,
        )

        self._transactions.add(PayPalTransactionORM(
            paypal_order_id=order_id,
            user_id=user_id,
            amount=amount,
            currency=charge.currency,
            base_amount=float(charge.base_amount),
            base_currency=charge.base_currency,
            exchange_rate=float(charge.exchange_rate),
            status="CREATED",
            cart_items=[line.snapshot() for line in quote.lines],
            shipping_info={
                **request.model_dump(mode="json", include=set(_SHIPPING_FIELDS)),
                **({AUTHORIZE_KEY: True} if authorize_only and not simulated else {}),
            },
            discount_codes=request.discount_codes or [],
            customer_notes=request.customer_notes,
            is_pay_in_3=request.is_pay_in_3,
        ))
        self._transactions.commit()

        return {
            "order_id": order_id,
            "amount": amount,
            "currency": charge.currency,
            "base_amount": float(charge.base_amount),
            "base_currency": charge.base_currency,
            "exchange_rate": float(charge.exchange_rate),
            "status": order_status,
            "is_simulated": simulated,
            "environment": "simulation" if simulated else self._client.environment,
            "links": links,
            "approve_url": approve_url,
            "is_pay_in_3": request.is_pay_in_3,
        }

    def _start_provider_order(
        self, amount: float, currency: str, request: CreatePayPalOrderRequest, return_url: str, cancel_url: str,
        authorize_only: bool = False,
    ) -> Tuple[str, str, List[Dict[str, Any]], Optional[str], bool]:
        if not self._client.is_configured:
            if not self._allow_simulation:
                raise PayPalCheckoutError("PayPal is not configured in the current environment.")
            return f"sim_order_{int(self._clock() * 1000)}", "CREATED", [], None, True
        create_kwargs: Dict[str, Any] = {
            "amount": amount,
            "currency": currency,
            "reference_id": request.reference_id,
            "return_url": return_url,
            "cancel_url": cancel_url,
            "is_pay_in_3": request.is_pay_in_3,
        }
        if _supports_kwarg(self._client.create_order, "brand_name"):
            create_kwargs["brand_name"] = self._store_name
        if _supports_kwarg(self._client.create_order, "locale"):
            create_kwargs["locale"] = getattr(request, "locale", None)
        if _supports_kwarg(self._client.create_order, "shipping_preference"):
            create_kwargs["shipping_preference"] = "NO_SHIPPING"
        if authorize_only:  # the money is only held: shipping the order captures it
            create_kwargs["authorize_only"] = True
        try:
            data = self._client.create_order(**create_kwargs)
        except PayPalAPIError as exc:
            logger.error("PayPal order creation failed: %s (details: %s)", exc, sanitize_paypal_error(getattr(exc, "details", None)))
            raise PayPalCheckoutError("Unable to start the PayPal payment. Please try again later.")
        links = data.get("links", [])
        approve_url = next((link.get("href") for link in links if link.get("rel") == "approve"), None)
        return data.get("id"), data.get("status", "CREATED"), links, approve_url, False

    # ---- capture -----------------------------------------------------------------

    def capture_order(self, request: CapturePayPalOrderRequest, current_user: Optional[UserInternal]) -> Dict[str, Any]:
        if not current_user or not current_user.id:
            raise AuthenticationFailedError("Authentication required to complete the order.")

        tx = self._authorized_transaction(request.paypal_order_id, current_user)
        if getattr(tx, "status", None) in TERMINAL_NON_COMPLETABLE_STATUSES:
            raise PayPalCheckoutError(NOT_COMPLETABLE_MESSAGE)
        already_completed = bool(tx.order_id)
        simulated = (
            not self._client.is_configured and self._allow_simulation
            and request.paypal_order_id.startswith("sim_")
        )

        # Capture with PayPal only once: a session already captured (by an earlier attempt or
        # reported by a webhook) is finalized without asking PayPal to charge again.
        if not tx.capture_id:
            # Re-validate stock and discount eligibility before charging PayPal to avoid
            # capturing funds when an item or discount was exhausted after create_order.
            if tx.cart_items and self._quoter is not None:
                snapshot_items = [
                    SimpleNamespace(
                        product_id=item["product_id"],
                        variant_id=item.get("variant_id"),
                        size_value=item.get("size_value"),
                        quantity=item["quantity"],
                    )
                    for item in tx.cart_items
                ]
                saved = getattr(tx, "shipping_info", None) or {}
                try:
                    reval_kwargs: Dict[str, Any] = {
                        "user_id": current_user.id,
                        "delivery_method": DeliveryMethod.coerce(saved.get("delivery_method")),
                        "shipping_country": saved.get("shipping_country"),
                        "billing_country": saved.get("billing_country"),
                    }
                    if _supports_kwarg(self._quoter.quote, "shipping_postal_code"):
                        reval_kwargs["shipping_postal_code"] = saved.get("shipping_postal_code")
                    self._quoter.quote(snapshot_items, tx.discount_codes or None, **reval_kwargs)
                except (DomainValidationError, BusinessRuleViolationError) as exc:
                    raise PayPalCheckoutError(str(exc)) from exc

            # SECURITY: sim_ ids never bypass capture when PayPal is configured.
            held = bool((getattr(tx, "shipping_info", None) or {}).get(AUTHORIZE_KEY)) and not simulated
            if held:
                capture_id = self._authorize_and_reconcile(tx)
                tx = self._finalizer.record_capture(tx, capture_id, authorized=True)
            else:
                capture_id = f"{SIMULATED_CAPTURE_PREFIX}{request.paypal_order_id}" if simulated else self._capture_and_reconcile(tx)
                tx = self._finalizer.record_capture(tx, capture_id)

        order = self._finalizer.finalize_captured_transaction(tx, current_user)
        simulated = tx.capture_id.startswith(SIMULATED_CAPTURE_PREFIX)
        result = {
            "success": True,
            "order_number": order.order_number,
            "order_id": order.id,
            "transaction_id": tx.capture_id,
            "payment_method": getattr(order, "payment_method", None) or payment_method_for(tx),
            "environment": "simulation" if simulated else self._client.environment,
            "is_simulated": simulated,
        }
        if already_completed:
            result["idempotent"] = True
        return result

    def _authorized_transaction(self, paypal_order_id: str, user: UserInternal) -> PayPalTransactionORM:
        tx = self._transactions.get_by_paypal_order_id(paypal_order_id)
        if not tx:
            raise PayPalCheckoutError("PayPal transaction not found or not linked to any valid checkout session.")
        # SECURITY: only the owner may capture; ownerless (legacy) sessions are never claimable.
        if tx.user_id is None or tx.user_id != user.id:
            raise PayPalSessionForbiddenError("Unauthorized access: the PayPal session belongs to another user.")
        return tx

    def _capture_and_reconcile(self, tx: PayPalTransactionORM) -> str:
        """Capture with PayPal; only a COMPLETED capture matching the snapshot is accepted."""
        paypal_order_id = tx.paypal_order_id
        try:
            data = self._client.capture_order(paypal_order_id)
        except PayPalAPIError as exc:
            if not is_already_captured_error(exc):
                logger.error("PayPal capture failed for order %s: %s (details: %s)", paypal_order_id, exc, sanitize_paypal_error(getattr(exc, "details", None)))
                raise PayPalCheckoutError("Unable to complete the PayPal payment. Check your account status or try again.")
            # Captured earlier (lost response, crash before commit): read the existing capture instead.
            data = self._order_details(paypal_order_id)

        if data.get("status") != "COMPLETED":
            logger.warning("PayPal capture status not COMPLETED for %s: %s", paypal_order_id, data.get("status"))
            raise PayPalCheckoutError(
                f"PayPal transaction not completed (status: {data.get('status')}). Only the COMPLETED status is considered valid."
            )
        return verify_capture(capture_from_order(data), tx)

    def _authorize_and_reconcile(self, tx: PayPalTransactionORM) -> str:
        """Authorize with PayPal (hold the money); only an authorization matching the snapshot is accepted."""
        paypal_order_id = tx.paypal_order_id
        try:
            data = self._client.authorize_order(paypal_order_id)
        except PayPalAPIError as exc:
            if not is_already_authorized_error(exc):
                logger.error("PayPal authorization failed for order %s: %s (details: %s)", paypal_order_id, exc, sanitize_paypal_error(getattr(exc, "details", None)))
                raise PayPalCheckoutError("Unable to complete the PayPal payment. Check your account status or try again.")
            data = self._order_details(paypal_order_id)  # authorized earlier (lost response): read it instead
        return verify_authorization(authorization_from_order(data), tx)

    def _order_details(self, paypal_order_id: str) -> Dict[str, Any]:
        try:
            return self._client.get_order_details(paypal_order_id)
        except PayPalAPIError as exc:
            logger.error("PayPal order lookup failed for %s: %s (details: %s)", paypal_order_id, exc, sanitize_paypal_error(getattr(exc, "details", None)))
            raise PayPalCheckoutError("Unable to complete the PayPal payment. Check your account status or try again.")
