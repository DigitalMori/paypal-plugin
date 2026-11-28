from fastapi.testclient import TestClient
from app.main import app
from app.core.config import settings
from app.core.plugins import plugin_manager

client = TestClient(app)

from tests.conftest import ADMIN_HEADERS, SELLER_HEADERS, CUSTOMER_HEADERS

import pytest
from cryptography.hazmat.primitives.asymmetric import ed25519

# Offline signing key of the test suite; only its public half is trusted by the server.
TEST_PLUGIN_SIGNING_KEY = ed25519.Ed25519PrivateKey.generate()
TEST_PLUGIN_PUBLIC_KEY_HEX = TEST_PLUGIN_SIGNING_KEY.public_key().public_bytes_raw().hex()


@pytest.fixture(autouse=True)
def _trusted_plugin_public_key(monkeypatch):
    """Every test runs with PLUGIN_PUBLIC_KEY set to the suite's offline key."""
    monkeypatch.setattr(settings, "PLUGIN_PUBLIC_KEY", TEST_PLUGIN_PUBLIC_KEY_HEX, raising=False)


def _plugin_dir_for_signing(files):
    """Materialize plugin files in a temp dir so signatures can be bound to the content digest."""
    import tempfile
    from pathlib import Path
    d = Path(tempfile.mkdtemp(prefix="zs_plugin_sig_"))
    for rel, content in files.items():
        target = d / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode() if isinstance(content, str) else content)
    return d



























































def _signed_plugin_zip(plugin_id, code, signature):
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(f"{plugin_id}/plugin.py", code)
        zf.writestr(f"{plugin_id}/__init__.py", "")
        zf.writestr(f"{plugin_id}/signature.sig", signature)
    return buf.getvalue()


def _upload(plugin_id, zip_bytes):
    return client.post(
        f"{settings.API_V1_STR}/plugins/upload",
        files={"file": (f"{plugin_id}.zip", zip_bytes, "application/zip")},
        headers=ADMIN_HEADERS,
    )










def test_disabled_plugin_api_routes_return_404():
    """SECURITY: disabling a plugin must block its mounted API routes with 404."""
    toggle_url = f"{settings.API_V1_STR}/plugins/random_quotes/toggle"
    quote_url = f"{settings.API_V1_STR}/plugins/random-quotes/quote"
    paypal_config_url = f"{settings.API_V1_STR}/plugins/paypal/config"
    paypal_toggle_url = f"{settings.API_V1_STR}/plugins/paypal/toggle"

    try:
        assert client.patch(toggle_url, json={"is_enabled": False}, headers=ADMIN_HEADERS).status_code == 200
        assert client.get(quote_url, headers=ADMIN_HEADERS).status_code == 404

        assert client.patch(paypal_toggle_url, json={"is_enabled": False}, headers=ADMIN_HEADERS).status_code == 200
        assert client.get(paypal_config_url).status_code == 404
    finally:
        client.patch(toggle_url, json={"is_enabled": True}, headers=ADMIN_HEADERS)
        client.patch(paypal_toggle_url, json={"is_enabled": True}, headers=ADMIN_HEADERS)

    assert client.get(quote_url, headers=ADMIN_HEADERS).status_code == 200
    assert client.get(paypal_config_url).status_code == 200
