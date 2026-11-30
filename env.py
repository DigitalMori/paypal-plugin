"""Settings the PayPal plugin reads from the environment itself (the core knows nothing about them)."""

from functools import lru_cache
from typing import Any, Optional

from pydantic_settings import BaseSettings, SettingsConfigDict


class PayPalEnvironment(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    PAYPAL_WEBHOOK_ID: Optional[str] = None      # fallback Webhook ID used for signature verification


@lru_cache
def _environment() -> PayPalEnvironment:
    return PayPalEnvironment()


def default_webhook_id() -> str:
    return _environment().PAYPAL_WEBHOOK_ID or ""


_SIMULATION_ENVIRONMENTS = frozenset({"dev", "development", "local", "test", "testing"})


def simulation_allowed(app_settings: Any) -> bool:
    """Simulated PayPal payments only in an explicit development/test environment with ALLOW_PAYMENT_SIMULATION.

    ``DEBUG`` alone is not enough: it is often switched on for a diagnosis on a reachable store, where a
    simulated capture would place real orders for free.
    """
    allowed = getattr(app_settings, "payment_simulation_allowed", None)
    if isinstance(allowed, bool):
        return allowed
    env = str(getattr(app_settings, "ENVIRONMENT", "") or "").strip().lower()
    return env in _SIMULATION_ENVIRONMENTS and bool(getattr(app_settings, "ALLOW_PAYMENT_SIMULATION", False))
