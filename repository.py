"""Persistence of PayPal checkout sessions (the plugin owns its table)."""

from typing import Optional

from sqlalchemy.orm import Session

from app.plugins.paypal.models import PayPalTransactionORM


class PayPalTransactionRepository:
    def __init__(self, db: Session):
        self.db = db

    def get_by_paypal_order_id(self, paypal_order_id: str) -> Optional[PayPalTransactionORM]:
        return self.db.query(PayPalTransactionORM).filter(
            PayPalTransactionORM.paypal_order_id == paypal_order_id
        ).first()

    def find_by_reference(self, reference: str) -> Optional[PayPalTransactionORM]:
        """Match either the PayPal order id or the capture id (webhooks may send either)."""
        return self.db.query(PayPalTransactionORM).filter(
            (PayPalTransactionORM.paypal_order_id == reference) | (PayPalTransactionORM.capture_id == reference)
        ).first()

    def get_by_capture_id(self, capture_id: str) -> Optional[PayPalTransactionORM]:
        return self.db.query(PayPalTransactionORM).filter(PayPalTransactionORM.capture_id == capture_id).first()

    def lock(self, tx: PayPalTransactionORM) -> PayPalTransactionORM:
        """Re-read the session under a row lock (SELECT ... FOR UPDATE) until the next commit."""
        return (
            self.db.query(PayPalTransactionORM)
            .filter(PayPalTransactionORM.id == tx.id)
            .with_for_update()
            .populate_existing()
            .one()
        )

    def add(self, tx: PayPalTransactionORM) -> PayPalTransactionORM:
        self.db.add(tx)
        return tx

    def commit(self) -> None:
        self.db.commit()
