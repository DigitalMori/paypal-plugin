"""PayPal plugin domain errors (each declares its HTTP status, see DomainException)."""

from app.core.exceptions import DomainException, DomainValidationError, PermissionDeniedError


class PayPalCheckoutError(DomainValidationError):
    """The checkout cannot proceed (400). Messages are safe to show: provider details are only logged."""


class PayPalSessionForbiddenError(PermissionDeniedError):
    """The PayPal session belongs to another account (403)."""


class PayPalConfigurationError(DomainException):
    status_code = 500
