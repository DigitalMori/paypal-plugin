"""PayPal as a wallet processor for Google Pay ("sdk" flow of app.core.wallets): no network, in-memory database."""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.wallets import FAILED, GOOGLE_PAY, REQUIRES_ACTION, SUCCEEDED, WalletContext
from app.db.base import Base
from app.plugins.paypal.errors import PayPalCheckoutError
from app.plugins.paypal.finalizer import payment_method_for
from app.plugins.paypal.models import PayPalTransactionORM
from app.plugins.paypal.service import PayPalAPIError
from app.plugins.paypal.wallet import PayPalWalletProcessor, paypal_wallet_processor
from app.schemas.wallets import WalletPayRequest
from app.services.currency.presentment import ChargeQuote


@pytest.fixture
def session():
    import app.db.models  # noqa: F401  (registers every table)
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as db:
        yield db


class FakePayPal:
    client_id = "client-123"
    environment = "sandbox"
    is_configured = True

    def __init__(self, captured_value="30.00", status="COMPLETED", already_captured=False):
        self.captured_value, self.status, self.already_captured, self.calls = captured_value, status, already_captured, []

    def create_wallet_order(self, amount, currency, reference_id, description):
        self.calls.append(("create", str(amount), currency))
        return {"id": "PAYPAL-ORDER-1", "status": "CREATED"}

    def _order(self):
        capture = {"id": "CAP-1", "status": self.status, "amount": {"value": self.captured_value, "currency_code": "EUR"}}
        return {"id": "PAYPAL-ORDER-1", "purchase_units": [{"payments": {"captures": [capture]}}]}

    def capture_order(self, order_id):
        self.calls.append(("capture", order_id))
        if self.already_captured:
            raise PayPalAPIError("already", status_code=422, details={"details": [{"issue": "ORDER_ALREADY_CAPTURED"}]})
        return self._order()

    def get_order_details(self, order_id):
        self.calls.append(("details", order_id))
        return self._order()


def _ctx(session, user_id=7):
    quote = SimpleNamespace(total=30.0, lines=[SimpleNamespace(snapshot=lambda: {"product_id": 1, "quantity": 1})])
    charges = MagicMock()
    charges.charge.return_value = ChargeQuote(Decimal("30.00"), "EUR", Decimal("30.00"), "EUR", Decimal("1"))
    orders = MagicMock()
    orders.create_order.return_value = SimpleNamespace(id=9, order_number="ORD-9", total_amount=30.0)
    return WalletContext(session=session, user=SimpleNamespace(id=user_id), quote=lambda _r: quote, charges=charges,
                         orders=orders, store_name="Zen", store_country="IT")


def _request():
    return WalletPayRequest(items=[{"product_id": 1, "quantity": 1}], shipping_country="IT")


def test_client_config_is_the_sdk_flow(session):
    config = PayPalWalletProcessor(FakePayPal()).client_config(GOOGLE_PAY, _request(), _ctx(session))
    assert (config["flow"], config["amount"], config["currency"], config["country_code"]) == ("sdk", "30.00", "EUR", "IT")
    assert config["sdk"] == {"client_id": "client-123", "currency": "EUR", "components": "googlepay"}


def test_start_creates_the_paypal_order_then_confirm_captures_once(session):
    fake, ctx = FakePayPal(), _ctx(session)
    processor = PayPalWalletProcessor(fake)
    started = processor.start(GOOGLE_PAY, "", _request(), ctx)
    assert (started.status, started.reference) == (REQUIRES_ACTION, "PAYPAL-ORDER-1")
    assert started.client_action == {"type": "paypal_google_pay", "order_id": "PAYPAL-ORDER-1"}
    assert fake.calls == [("create", "30.00", "EUR")]  # the server-side amount
    assert ctx.orders.create_order.call_count == 0

    done = processor.confirm(GOOGLE_PAY, "PAYPAL-ORDER-1", ctx)
    assert (done.status, done.order_number) == (SUCCEEDED, "ORD-9")
    tx = session.query(PayPalTransactionORM).one()
    assert (tx.status, tx.capture_id, tx.order_id) == ("COMPLETED", "CAP-1", 9)
    assert payment_method_for(tx) == "Google Pay (PayPal)"
    assert ctx.orders.create_order.call_args.kwargs["payload"].payment_method == "Google Pay (PayPal)"

    again = processor.confirm(GOOGLE_PAY, "PAYPAL-ORDER-1", ctx)
    assert again.status == SUCCEEDED and ctx.orders.create_order.call_count == 1


def test_already_captured_order_is_read_back(session):
    fake, ctx = FakePayPal(already_captured=True), _ctx(session)
    processor = PayPalWalletProcessor(fake)
    processor.start(GOOGLE_PAY, "", _request(), ctx)
    assert processor.confirm(GOOGLE_PAY, "PAYPAL-ORDER-1", ctx).status == SUCCEEDED
    assert ("details", "PAYPAL-ORDER-1") in fake.calls


def test_amount_mismatch_or_incomplete_capture_never_places_an_order(session):
    ctx = _ctx(session)
    processor = PayPalWalletProcessor(FakePayPal(captured_value="1.00"))
    processor.start(GOOGLE_PAY, "", _request(), ctx)
    with pytest.raises(PayPalCheckoutError, match="Amount reconciliation"):
        processor.confirm(GOOGLE_PAY, "PAYPAL-ORDER-1", ctx)
    assert ctx.orders.create_order.call_count == 0


def test_another_customer_cannot_confirm(session):
    processor = PayPalWalletProcessor(FakePayPal())
    processor.start(GOOGLE_PAY, "", _request(), _ctx(session))
    with pytest.raises(PayPalCheckoutError):
        processor.confirm(GOOGLE_PAY, "PAYPAL-ORDER-1", _ctx(session, user_id=99))


def test_simulation_and_availability(session):
    assert paypal_wallet_processor({}, allow_simulation=False) is None
    assert paypal_wallet_processor({"paypal_client_id": "c", "paypal_secret_key": "s"}, False) is not None
    simulated = paypal_wallet_processor({}, allow_simulation=True)
    ctx = _ctx(session)
    assert simulated.client_config(GOOGLE_PAY, _request(), ctx)["simulated"] is True
    result = simulated.start(GOOGLE_PAY, "", _request(), ctx)
    assert result.status == SUCCEEDED and result.order_number == "ORD-9"
    assert not simulated.supports("apple_pay")


def test_r3_07_stock_gone_before_confirm_means_no_capture(session):
    """The snapshot is priced again before the capture: no charge (and no refund) for goods that ran out."""
    from app.core.exceptions import BusinessRuleViolationError

    fake, ctx = FakePayPal(), _ctx(session)
    processor = PayPalWalletProcessor(fake)
    started = processor.start(GOOGLE_PAY, "", _request(), ctx)
    priced = []

    def sold_out(request):
        priced.append(request)
        raise BusinessRuleViolationError("Product 1 is out of stock.")

    ctx = WalletContext(session=ctx.session, user=ctx.user, quote=sold_out, charges=ctx.charges,
                        orders=ctx.orders, store_name=ctx.store_name, store_country=ctx.store_country)
    with pytest.raises(PayPalCheckoutError, match="out of stock"):
        processor.confirm(GOOGLE_PAY, started.reference, ctx)
    assert ("capture", started.reference) not in fake.calls
    assert priced and priced[0].items[0].product_id == 1 and priced[0].shipping_country == "IT"
    ctx.orders.create_order.assert_not_called()
