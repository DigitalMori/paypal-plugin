"""Regression tests for the R3 assessment on the PayPal plugin."""

from datetime import timedelta
from types import SimpleNamespace


def _tx(db, user_id, order_id, status, age=timedelta(0)):
    from app.core.utils import utc_now
    from app.plugins.paypal.models import PayPalTransactionORM

    row = PayPalTransactionORM(
        paypal_order_id=order_id, user_id=user_id, amount=10.0, currency="EUR", status=status, cart_items=[],
        capture_id=f"CAP-{order_id}" if status not in ("CREATED",) else None, created_at=utc_now() - age,
    )
    db.add(row)
    return row


def _plugin():
    from app.plugins.paypal.plugin import PayPalPlugin
    return PayPalPlugin(settings_loader=lambda _s: SimpleNamespace(extra_settings={}))


def test_r3_05_paypal_cannot_be_removed_while_payments_depend_on_it(db_session):
    from app.db.models import UserORM
    from app.plugins.paypal.models import PayPalTransactionORM

    user = db_session.query(UserORM).first()
    _tx(db_session, user.id, "R305-DONE", "COMPLETED")
    _tx(db_session, user.id, "R305-OLD", "CREATED", age=timedelta(hours=5))
    db_session.commit()
    assert _plugin().removal_blockers(db_session) == []

    _tx(db_session, user.id, "R305-CAP", "CAPTURED")
    _tx(db_session, user.id, "R305-LIVE", "CREATED", age=timedelta(minutes=20))
    db_session.commit()
    reasons = _plugin().removal_blockers(db_session)
    assert any("CAP-R305-CAP" in r for r in reasons)
    assert any("1 PayPal payment(s) started" in r for r in reasons)

    db_session.query(PayPalTransactionORM).filter(PayPalTransactionORM.paypal_order_id.like("R305-%")).delete(synchronize_session=False)
    db_session.commit()


def test_r3_09_secret_key_is_a_password_field():
    fields = {f["key"]: f for f in _plugin().get_extra_settings_schema()}
    assert fields["paypal_secret_key"]["type"] == "password"


def test_r3_09_requests_are_validated_like_stripe():
    import pytest
    from pydantic import ValidationError

    from app.plugins.paypal.schemas import CapturePayPalOrderRequest, CreatePayPalOrderRequest

    assert CreatePayPalOrderRequest(locale="it-IT").locale == "it-IT"
    assert CreatePayPalOrderRequest(locale="it_IT").locale == "it-IT"
    for bad in ("it", "x" * 10, "it-IT;evil", "", None):
        assert CreatePayPalOrderRequest(locale=bad).locale is None
    with pytest.raises(ValidationError):
        CreatePayPalOrderRequest(shipping_email="nope")
    with pytest.raises(ValidationError):
        CreatePayPalOrderRequest(discount_codes=["X" * 65])
    with pytest.raises(ValidationError):
        CapturePayPalOrderRequest(paypal_order_id="PP1", discount_codes=["X" * 65])
