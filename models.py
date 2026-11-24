"""SQLAlchemy ORM models for PayPal plugin."""

from sqlalchemy import (
    Column,
    Integer,
    String,
    Float,
    Boolean,
    Text,
    DateTime,
    ForeignKey,
    JSON,
)
from sqlalchemy.orm import relationship

from app.db.base import Base
from app.core.utils import utc_now


class PayPalTransactionORM(Base):
    """SQLAlchemy ORM model for immutable PayPal checkout sessions and transaction reconciliation."""

    __tablename__ = "paypal_transactions"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    paypal_order_id = Column(String(100), unique=True, nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True)
    # What PayPal charges: ``amount`` in ``currency`` (the customer's presentment currency).
    amount = Column(Float, nullable=False)
    currency = Column(String(10), nullable=False, default="EUR")
    # Authoritative store-currency total and the rate used (``amount = base_amount * exchange_rate``).
    # NULL on sessions created before multi-currency: ``amount`` was then already in the base currency.
    base_amount = Column(Float, nullable=True)
    base_currency = Column(String(3), nullable=True)
    exchange_rate = Column(Float, nullable=True)
    status = Column(String(50), nullable=False, default="CREATED")  # "CREATED", "COMPLETED", "FAILED"
    cart_items = Column(JSON, nullable=False, default=list)
    shipping_info = Column(JSON, nullable=True, default=dict)
    discount_codes = Column(JSON, nullable=True, default=list)
    customer_notes = Column(Text, nullable=True)
    is_pay_in_3 = Column(Boolean, nullable=False, default=False)
    capture_id = Column(String(100), nullable=True)
    order_id = Column(Integer, ForeignKey("orders.id", ondelete="SET NULL"), nullable=True, index=True)
    created_at = Column(DateTime, nullable=False, default=utc_now)
    updated_at = Column(DateTime, nullable=False, default=utc_now, onupdate=utc_now)

    user = relationship("UserORM", backref="paypal_transactions")
    order = relationship("OrderORM", backref="paypal_transactions")
