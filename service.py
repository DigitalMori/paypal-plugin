"""PayPal REST API Client supporting Sandbox and Production environments.

Handles OAuth2 authentication, Order creation, Capture, and Refunds
following PayPal v2 Checkout REST API standards.
"""

import base64
import hashlib
import logging
import threading
import time
from typing import Dict, Any, Mapping, Optional, Tuple
import httpx

from decimal import Decimal

from app.core.currencies import get_currency

logger = logging.getLogger(__name__)


SANDBOX_BASE_URL = "https://api-m.sandbox.paypal.com"
PRODUCTION_BASE_URL = "https://api-m.paypal.com"


# Currencies PayPal accepts for checkout payments (developer.paypal.com/api/rest/reference/currency-codes).
# HUF, JPY and TWD do not support decimals.
PAYPAL_CURRENCIES = frozenset({
    "AUD", "BRL", "CAD", "CNY", "CZK", "DKK", "EUR", "HKD", "HUF", "ILS", "JPY", "MYR", "MXN", "TWD",
    "NZD", "NOK", "PHP", "PLN", "GBP", "SGD", "SEK", "CHF", "THB", "USD",
})
PAYPAL_DECIMALS = {"HUF": 0, "JPY": 0, "TWD": 0}


def paypal_decimals(currency: str) -> int:
    code = (currency or "").upper()
    return PAYPAL_DECIMALS.get(code, get_currency(code).minor_units)


def minimum_charge(currency: str) -> Decimal:
    """Smallest chargeable amount: one minor unit in PayPal's precision for ``currency``."""
    return Decimal(1).scaleb(-paypal_decimals(currency))


def format_paypal_amount(amount: Any, currency: str) -> str:
    """Amount string in the precision PayPal requires for ``currency`` ("12.50", "1250" for JPY/HUF)."""
    from decimal import ROUND_HALF_UP
    return f"{Decimal(str(amount)).quantize(minimum_charge(currency), rounding=ROUND_HALF_UP):f}"


PRODUCTION = "production"
SANDBOX = "sandbox"
_ENVIRONMENT_ALIASES = {"production": PRODUCTION, "live": PRODUCTION, "prod": PRODUCTION, "sandbox": SANDBOX}


def normalize_environment(value: Any) -> str:
    """``production`` or ``sandbox`` (None: the sandbox default); "" for anything else, "" included.

    "" means "not usable" (e.g. sandbox refused on a production store): the client is not configured.
    """
    if value is None:
        return SANDBOX
    return _ENVIRONMENT_ALIASES.get(str(value).strip().lower(), "")


class PayPalAPIError(Exception):
    """Exception raised when a PayPal API request fails.

    The message never carries the response body: PayPal responses can hold payer data. ``details``
    keeps the parsed error (needed to recognise ``ORDER_ALREADY_CAPTURED``); log it only through
    ``sanitize_paypal_error``.
    """

    def __init__(self, message: str, status_code: Optional[int] = None, details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.status_code = status_code
        self.details = details or {}


def sanitize_paypal_error(details: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """Only the non-sensitive parts of a PayPal error body (name, debug id, issue codes) for the logs."""
    if not isinstance(details, Mapping):
        return {}
    safe: Dict[str, Any] = {k: details[k] for k in ("name", "debug_id", "error") if details.get(k) is not None}
    issues = [d.get("issue") for d in details.get("details") or [] if isinstance(d, Mapping) and d.get("issue")]
    if issues:
        safe["issues"] = issues
    return safe


def _error_details(res: httpx.Response) -> Dict[str, Any]:
    if not res.headers.get("content-type", "").startswith("application/json"):
        return {}
    try:
        body = res.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _api_error(action: str, res: httpx.Response) -> "PayPalAPIError":
    return PayPalAPIError(f"PayPal {action} failed (HTTP {res.status_code})", status_code=res.status_code, details=_error_details(res))


VERIFY_TIMEOUT_SECONDS = 5.0

# OAuth tokens are valid for hours: one per credential pair and process, not one per request.
_TOKEN_CACHE: Dict[Tuple[str, str, str], Tuple[str, float]] = {}
_TOKEN_CACHE_LOCK = threading.Lock()


class PayPalClient:
    """HTTP client for PayPal v2 REST APIs with token caching and environment switching."""

    def __init__(
        self,
        client_id: str,
        secret_key: str,
        environment: str = "sandbox",
        webhook_id: Optional[str] = None,
    ):
        self.client_id = (client_id or "").strip()
        self.secret_key = (secret_key or "").strip()
        self.environment = normalize_environment(environment)
        self.webhook_id = (webhook_id or "").strip()

    @property
    def is_configured(self) -> bool:
        """Return True if client_id, secret_key and a known environment are configured."""
        return bool(self.client_id and self.secret_key and self.environment)

    @property
    def base_url(self) -> str:
        """Select appropriate PayPal base URL depending on configured environment."""
        if self.environment == PRODUCTION:
            return PRODUCTION_BASE_URL
        return SANDBOX_BASE_URL

    def _get_auth_header(self) -> str:
        """Build Basic authentication header from client_id and secret_key."""
        credentials = f"{self.client_id}:{self.secret_key}"
        encoded = base64.b64encode(credentials.encode("utf-8")).decode("utf-8")
        return f"Basic {encoded}"

    def _token_cache_key(self) -> Tuple[str, str, str]:
        return (self.environment, self.client_id, hashlib.sha256(self.secret_key.encode("utf-8")).hexdigest())

    def get_access_token(self, force_refresh: bool = False) -> str:
        """Obtain or return the cached OAuth 2.0 access token (shared by every client of the process)."""
        if not self.is_configured:
            raise PayPalAPIError("PayPal Client ID and Secret Key are not configured.")

        key = self._token_cache_key()
        now = time.time()
        with _TOKEN_CACHE_LOCK:
            cached = _TOKEN_CACHE.get(key)
        if not force_refresh and cached and now < cached[1] - 60:
            return cached[0]

        url = f"{self.base_url}/v1/oauth2/token"
        headers = {
            "Authorization": self._get_auth_header(),
            "Content-Type": "application/x-www-form-urlencoded",
        }
        data = {"grant_type": "client_credentials"}

        try:
            with httpx.Client(timeout=15.0) as client:
                res = client.post(url, headers=headers, data=data)
        except Exception as exc:
            raise PayPalAPIError(f"Network error while requesting the PayPal token: {type(exc).__name__}")

        if res.status_code != 200:
            raise _api_error("authentication", res)

        json_data = res.json()
        token = json_data.get("access_token")
        expires_in = int(json_data.get("expires_in", 3600))

        if not token:
            raise PayPalAPIError("PayPal response without a valid access_token.")

        with _TOKEN_CACHE_LOCK:
            _TOKEN_CACHE[key] = (token, now + expires_in)
        return token

    def create_order(
        self,
        amount: float,
        currency: str = "EUR",
        reference_id: Optional[str] = None,
        return_url: Optional[str] = None,
        cancel_url: Optional[str] = None,
        is_pay_in_3: bool = False,
        brand_name: Optional[str] = None,
        locale: Optional[str] = None,
        shipping_preference: str = "NO_SHIPPING",
        authorize_only: bool = False,
    ) -> Dict[str, Any]:
        """Create a PayPal v2 order for checkout.

        Supports standard single payments and Pay in 3 installments (paylater).
        Defaults to ``shipping_preference="NO_SHIPPING"`` so the buyer cannot override the
        checkout shipping country/postal code inside PayPal and cause a VAT/OSS mismatch.
        """
        token = self.get_access_token()
        url = f"{self.base_url}/v2/checkout/orders"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Prefer": "return=representation",
        }

        formatted_amount = format_paypal_amount(max(Decimal(str(amount)), minimum_charge(currency)), currency)
        ref = reference_id or f"ORD-{int(time.time() * 1000)}"
        safe_brand = (brand_name or "ZenShop").strip()[:127] or "ZenShop"

        experience_context: Dict[str, Any] = {
            "brand_name": safe_brand,
            "landing_page": "LOGIN",
            "user_action": "PAY_NOW",
            "shipping_preference": shipping_preference or "NO_SHIPPING",
            "return_url": return_url or "https://example.com/checkout/success",
            "cancel_url": cancel_url or "https://example.com/checkout/cancel",
        }

        if locale:
            experience_context["locale"] = locale
        if is_pay_in_3:
            experience_context["payment_method_preference"] = "IMMEDIATE_PAYMENT_REQUIRED"

        payload: Dict[str, Any] = {
            "intent": "AUTHORIZE" if authorize_only else "CAPTURE",
            "purchase_units": [
                {
                    "reference_id": ref,
                    "amount": {
                        "currency_code": currency.upper(),
                        "value": formatted_amount,
                    },
                    "description": f"{safe_brand} Order #{ref}"[:127],
                }
            ],
            "payment_source": {
                "paypal": {
                    "experience_context": experience_context,
                }
            },
        }

        try:
            with httpx.Client(timeout=15.0) as client:
                res = client.post(url, headers=headers, json=payload)
        except Exception as exc:
            raise PayPalAPIError(f"Network error while creating the PayPal order: {type(exc).__name__}")

        if res.status_code not in (200, 201):
            raise _api_error("order creation", res)

        return res.json()

    def create_wallet_order(self, amount: Any, currency: str, reference_id: str, description: str) -> Dict[str, Any]:
        """Order paid with a wallet through the JS SDK (Google Pay): no PayPal payment source, the browser
        confirms it with ``paypal.Googlepay().confirmOrder``."""
        token = self.get_access_token()
        payload = {
            "intent": "CAPTURE",
            "purchase_units": [{
                "reference_id": reference_id,
                "amount": {"currency_code": currency.upper(), "value": format_paypal_amount(Decimal(str(amount)), currency)},
                "description": description[:127],
            }],
        }
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Prefer": "return=representation"}
        try:
            with httpx.Client(timeout=15.0) as client:
                res = client.post(f"{self.base_url}/v2/checkout/orders", headers=headers, json=payload)
        except Exception as exc:
            raise PayPalAPIError(f"Network error while creating the PayPal order: {type(exc).__name__}")
        if res.status_code not in (200, 201):
            raise _api_error("order creation", res)
        return res.json()

    def capture_order(self, paypal_order_id: str) -> Dict[str, Any]:
        """Capture payment for an approved PayPal order."""
        from urllib.parse import quote
        token = self.get_access_token()
        url = f"{self.base_url}/v2/checkout/orders/{quote(str(paypal_order_id), safe='')}/capture"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Prefer": "return=representation",
        }

        try:
            with httpx.Client(timeout=15.0) as client:
                res = client.post(url, headers=headers, json={})
        except Exception as exc:
            raise PayPalAPIError(f"Network error while capturing the PayPal order: {type(exc).__name__}")

        if res.status_code not in (200, 201):
            raise _api_error("order capture", res)

        return res.json()

    def authorize_order(self, paypal_order_id: str) -> Dict[str, Any]:
        """Authorize an approved order created with intent AUTHORIZE: the money is held, not taken."""
        from urllib.parse import quote
        return self._post_json(f"/v2/checkout/orders/{quote(str(paypal_order_id), safe='')}/authorize", "order authorization")

    def capture_authorization(self, authorization_id: str, request_id: Optional[str] = None) -> Dict[str, Any]:
        """Take the whole authorized amount (the final capture). ``request_id`` makes a retry idempotent."""
        from urllib.parse import quote
        return self._post_json(
            f"/v2/payments/authorizations/{quote(str(authorization_id), safe='')}/capture", "authorization capture",
            {"final_capture": True}, request_id,
        )

    def void_authorization(self, authorization_id: str, request_id: Optional[str] = None) -> Dict[str, Any]:
        """Release an authorization: the customer is never charged."""
        from urllib.parse import quote
        return self._post_json(
            f"/v2/payments/authorizations/{quote(str(authorization_id), safe='')}/void", "authorization release",
            None, request_id,
        )

    def get_authorization(self, authorization_id: str) -> Dict[str, Any]:
        """An authorization as PayPal holds it now (CREATED, CAPTURED, VOIDED, EXPIRED ...)."""
        from urllib.parse import quote
        token = self.get_access_token()
        url = f"{self.base_url}/v2/payments/authorizations/{quote(str(authorization_id), safe='')}"
        try:
            with httpx.Client(timeout=15.0) as client:
                res = client.get(url, headers={"Authorization": f"Bearer {token}"})
        except Exception as exc:
            raise PayPalAPIError(f"Network error while reading the PayPal authorization: {type(exc).__name__}")
        if res.status_code != 200:
            raise _api_error("authorization lookup", res)
        return res.json()

    def _post_json(self, path: str, what: str, body: Optional[Dict[str, Any]] = None, request_id: Optional[str] = None) -> Dict[str, Any]:
        token = self.get_access_token()
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Prefer": "return=representation"}
        if request_id:
            headers["PayPal-Request-Id"] = request_id
        try:
            with httpx.Client(timeout=15.0) as client:
                res = client.post(f"{self.base_url}{path}", headers=headers, json=body if body is not None else {})
        except Exception as exc:
            raise PayPalAPIError(f"Network error during the PayPal {what}: {type(exc).__name__}")
        if res.status_code not in (200, 201, 204):
            raise _api_error(what, res)
        return res.json() if res.content else {}

    def get_order_details(self, paypal_order_id: str) -> Dict[str, Any]:
        """Retrieve details of an existing PayPal order."""
        from urllib.parse import quote
        token = self.get_access_token()
        url = f"{self.base_url}/v2/checkout/orders/{quote(str(paypal_order_id), safe='')}"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }

        try:
            with httpx.Client(timeout=15.0) as client:
                res = client.get(url, headers=headers)
        except Exception as exc:
            raise PayPalAPIError(f"Network error while retrieving the PayPal order: {type(exc).__name__}")

        if res.status_code != 200:
            raise _api_error("order retrieval", res)

        return res.json()

    def get_capture(self, capture_id: str) -> Dict[str, Any]:
        """Details of a captured payment (amount and currency it was charged in)."""
        from urllib.parse import quote
        token = self.get_access_token()
        url = f"{self.base_url}/v2/payments/captures/{quote(str(capture_id), safe='')}"
        try:
            with httpx.Client(timeout=15.0) as client:
                res = client.get(url, headers={"Authorization": f"Bearer {token}"})
        except Exception as exc:
            raise PayPalAPIError(f"Network error while reading the PayPal capture: {type(exc).__name__}")
        if res.status_code != 200:
            raise _api_error("capture lookup", res)
        return res.json()

    def get_dispute(self, dispute_id: str) -> Dict[str, Any]:
        """A customer dispute as PayPal holds it now (status and the disputed transactions)."""
        from urllib.parse import quote
        token = self.get_access_token()
        url = f"{self.base_url}/v1/customer/disputes/{quote(str(dispute_id), safe='')}"
        try:
            with httpx.Client(timeout=15.0) as client:
                res = client.get(url, headers={"Authorization": f"Bearer {token}"})
        except Exception as exc:
            raise PayPalAPIError(f"Network error while reading the PayPal dispute: {type(exc).__name__}")
        if res.status_code != 200:
            raise _api_error("dispute lookup", res)
        return res.json()

    def refund_capture(
        self, capture_id: str, amount: Optional[float] = None, currency: Optional[str] = None,
        request_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Refund a captured payment transaction.

        A partial ``amount`` is in the currency the capture was charged in; when ``currency`` is not
        given it is read from the capture, so a converted payment is never refunded in the wrong currency.
        ``request_id`` (``PayPal-Request-Id``) makes a retried refund idempotent.
        """
        from urllib.parse import quote
        if amount is not None and amount > 0 and not currency:
            currency = ((self.get_capture(capture_id).get("amount") or {}).get("currency_code") or "")
            if not currency:
                raise PayPalAPIError("Unable to determine the currency of the PayPal capture to refund.")
        token = self.get_access_token()
        url = f"{self.base_url}/v2/payments/captures/{quote(str(capture_id), safe='')}/refund"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        if request_id:
            headers["PayPal-Request-Id"] = request_id
        payload: Dict[str, Any] = {}
        if amount is not None and amount > 0:
            payload["amount"] = {
                "value": format_paypal_amount(amount, str(currency)),
                "currency_code": str(currency).upper(),
            }

        try:
            with httpx.Client(timeout=15.0) as client:
                res = client.post(url, headers=headers, json=payload)
        except Exception as exc:
            raise PayPalAPIError(f"Network error during the PayPal refund: {type(exc).__name__}")

        if res.status_code not in (200, 201):
            raise _api_error("refund", res)

        return res.json()

    def verify_webhook_signature(
        self,
        transmission_id: str,
        transmission_time: str,
        cert_url: str,
        auth_algo: str,
        transmission_sig: str,
        webhook_id: str,
        webhook_event: Dict[str, Any],
    ) -> bool:
        """Verify webhook signature via PayPal REST API verify-webhook-signature endpoint."""
        if not self.is_configured:
            # No shortcut, not even in tests: without credentials nothing can be verified, so nothing is trusted.
            logger.warning("PayPal webhook signature verification rejected: PayPal credentials are not configured.")
            return False

        token = self.get_access_token()
        url = f"{self.base_url}/v1/notifications/verify-webhook-signature"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        payload = {
            "auth_algo": auth_algo,
            "cert_url": cert_url,
            "transmission_id": transmission_id,
            "transmission_sig": transmission_sig,
            "transmission_time": transmission_time,
            "webhook_id": webhook_id,
            "webhook_event": webhook_event,
        }

        try:
            # Short timeout: this runs for every (possibly forged) webhook while holding a worker thread.
            with httpx.Client(timeout=VERIFY_TIMEOUT_SECONDS) as client:
                res = client.post(url, headers=headers, json=payload)
            if res.status_code == 200:
                data = res.json()
                return data.get("verification_status") == "SUCCESS"
        except Exception:
            return False
        return False


def production_environment_of(app_settings: Any, environment: Any) -> str:
    """The PayPal environment usable by this deployment.

    A production store never takes sandbox payments: sandbox buyer accounts are free, so anyone could
    pay with them and receive real goods. There the sandbox counts as not configured ("").
    """
    env = normalize_environment(environment)
    if env == SANDBOX and bool(getattr(app_settings, "is_production", False)):
        logger.error("PayPal is set to the sandbox environment on a production store: PayPal payments are disabled.")
        return ""
    return env


def build_paypal_client(extra: Mapping[str, Any], default_webhook_id: str = "", app_settings: Any = None) -> "PayPalClient":
    """A PayPalClient for the decrypted plugin fields ``extra`` of the store settings."""
    if app_settings is None:
        from app.core.config import settings as app_settings
    return PayPalClient(
        client_id=str(extra.get("paypal_client_id") or ""),
        secret_key=str(extra.get("paypal_secret_key") or ""),
        environment=production_environment_of(app_settings, extra.get("paypal_environment") or SANDBOX),
        webhook_id=str(extra.get("paypal_webhook_id") or "") or default_webhook_id or "",
    )


def paypal_client_from_settings(settings_orm: Any, default_webhook_id: str = "", app_settings: Any = None) -> "PayPalClient":
    """Build a PayPalClient from the plugin fields stored in the store ``extra_settings``."""
    from app.core.security import decrypt_field

    extra = dict(getattr(settings_orm, "extra_settings", None) or {})
    extra["paypal_secret_key"] = decrypt_field(extra.get("paypal_secret_key", "")) or ""
    return build_paypal_client(extra, default_webhook_id=default_webhook_id, app_settings=app_settings)
