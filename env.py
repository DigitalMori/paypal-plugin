"""Settings the PayPal plugin reads from the environment itself (the core knows nothing about them)."""

from functools import lru_cache
from typing import Optional

from pydantic_settings import BaseSettings, SettingsConfigDict


class PayPalEnvironment(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    PAYPAL_WEBHOOK_ID: Optional[str] = None      # fallback Webhook ID used for signature verification


@lru_cache
def _environment() -> PayPalEnvironment:
    return PayPalEnvironment()


def default_webhook_id() -> str:
    return _environment().PAYPAL_WEBHOOK_ID or ""
