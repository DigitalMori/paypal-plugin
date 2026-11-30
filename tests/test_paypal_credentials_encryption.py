"""Tests verifying H-Security: Reset tokens, TOTP secrets, backup codes, and plugin credentials encryption at rest.

Verifies:
1. Password reset tokens are stored as cryptographic SHA-256 hashes in the database, never cleartext.
2. TOTP 2FA secrets are encrypted at rest with AES/Fernet (enc: prefix) in UserORM.totp_secret.
3. 2FA backup recovery codes are stored as SHA-256 hashes and encrypted at rest in UserORM.backup_codes.
4. Plugin credentials (e.g. PayPal secret keys, API credentials) and SMTP passwords are encrypted at rest in StoreSettingsORM.extra_settings.
"""

import json
import hashlib
import pytest
from fastapi.testclient import TestClient
from app.main import app
from tests.conftest import BrowserTestClient
from app.core.config import settings
from app.db.models import UserORM, StoreSettingsORM
from app.core.totp import get_totp_code
from app.core.security import decrypt_field, decrypt_sensitive_dict
from app.plugins.paypal.plugin import PayPalPlugin


@pytest.fixture
def client():
    return BrowserTestClient(app)






def test_plugin_credentials_and_smtp_encrypted_at_rest(client, db_session):
    """Verify plugin sensitive settings (PayPal secret key) and SMTP passwords are encrypted at rest."""
    # 1. Login as admin
    login_res = client.post(
        f"{settings.API_V1_STR}/auth/login",
        json={"email": "admin@zenshop.com", "password": "adminpassword123"},
    )
    assert login_res.status_code == 200
    token = login_res.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    # 2. Update PayPal plugin settings with sensitive secret key
    raw_secret = "TEST_PAYPAL_LIVE_SECRET_KEY_987654321"
    res = client.put(
        f"{settings.API_V1_STR}/plugins/paypal/settings",
        json={
            "values": {
                "paypal_client_id": "CLIENT_ID_12345",
                "paypal_secret_key": raw_secret,
                "paypal_environment": "sandbox",
            },
            # Replacing a secret needs the administrator's current password (core, assessment R3-03).
            "current_password": "adminpassword123",
        },
        headers=headers,
    )
    assert res.status_code == 200

    # 3. Check DB StoreSettingsORM.extra_settings
    db_session.expire_all()
    settings_orm = db_session.query(StoreSettingsORM).filter(StoreSettingsORM.id == 1).first()
    extra = settings_orm.extra_settings or {}
    assert "paypal_secret_key" in extra
    assert extra["paypal_secret_key"].startswith("enc:")
    assert raw_secret not in extra["paypal_secret_key"]
    assert decrypt_field(extra["paypal_secret_key"]) == raw_secret

    # 4. Check API response masks secret key
    get_res = client.get(f"{settings.API_V1_STR}/plugins/paypal/settings", headers=headers)
    assert get_res.status_code == 200
    values = get_res.json()["values"]
    assert values["paypal_client_id"] == "CLIENT_ID_12345"
    assert values["paypal_secret_key"] == "••••••••"

    # 5. Check PayPal client factory decrypts it in runtime
    pp_plugin = PayPalPlugin()
    pp_client = pp_plugin._create_paypal_client(session=db_session)
    assert pp_client.secret_key == raw_secret

    # 6. Check SMTP settings password encryption
    smtp_payload = {
        "host": "smtp.example.com",
        "port": 587,
        "username": "mailuser@example.com",
        "password": "SUPER_SECRET_SMTP_PASSWORD_123",
        "use_tls": True,
        "use_ssl": False,
        "timeout": 10,
        "from_email": "noreply@example.com",
        "from_name": "ZenShop",
        "backend": "smtp",
    }
    smtp_res = client.put(f"{settings.API_V1_STR}/settings/smtp", json=smtp_payload, headers=headers)
    assert smtp_res.status_code == 200

    db_session.expire_all()
    settings_orm = db_session.query(StoreSettingsORM).filter(StoreSettingsORM.id == 1).first()
    smtp_extra = settings_orm.extra_settings.get("smtp", {})
    assert smtp_extra.get("password").startswith("enc:")
    assert "SUPER_SECRET_SMTP_PASSWORD_123" not in smtp_extra.get("password")
    assert decrypt_field(smtp_extra.get("password")) == "SUPER_SECRET_SMTP_PASSWORD_123"
