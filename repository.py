"""Persistence of PayPal checkout sessions (the plugin owns its table)."""

import logging
import threading
import time
from datetime import datetime, timedelta
from typing import Callable, List, Optional

from sqlalchemy.orm import Session

from app.core.utils import utc_now
from app.plugins.paypal.models import PayPalTransactionORM

logger = logging.getLogger(__name__)

# Past these periods a snapshot only duplicates what its order stores (or holds the PII of an unpaid
# session). Disputes keep their data longer, for the dispute itself. Captured sessions waiting for
# their order or refund keep it until they are settled.
PII_RETENTION = timedelta(days=30)
DISPUTE_PII_RETENTION = timedelta(days=180)
REDACTABLE_STATUSES = ("CREATED", "COMPLETED", "REFUNDED", "FAILED", "VOIDED")
LATE_REDACTABLE_STATUSES = ("DISPUTED",)
# Money taken but no order (yet) and no refund: once the account is gone nobody can complete them.
UNSETTLED_PAID_STATUSES = ("CAPTURED", "REFUND_PENDING")
PII_REDACTION_INTERVAL_SECONDS = 3600
_last_redaction = 0.0
_redaction_lock = threading.Lock()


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
        if not capture_id:
            return None
        return self.db.query(PayPalTransactionORM).filter(PayPalTransactionORM.capture_id == capture_id).first()

    def get_by_order_id(self, order_id: int) -> Optional[PayPalTransactionORM]:
        """The PayPal session that paid ``order_id`` (None for an order paid another way)."""
        return (
            self.db.query(PayPalTransactionORM)
            .filter(PayPalTransactionORM.order_id == order_id)
            .order_by(PayPalTransactionORM.id.desc())
            .first()
        )

    def lock(self, tx: PayPalTransactionORM) -> PayPalTransactionORM:
        """Re-read the session under a row lock (SELECT ... FOR UPDATE) until the next commit."""
        return (
            self.db.query(PayPalTransactionORM)
            .filter(PayPalTransactionORM.id == tx.id)
            .with_for_update()
            .populate_existing()
            .one()
        )

    def unsettled(self) -> List[PayPalTransactionORM]:
        """Every session whose money was taken but that has neither an order nor a refund."""
        return self.db.query(PayPalTransactionORM).filter(PayPalTransactionORM.status.in_(UNSETTLED_PAID_STATUSES)).all()

    def awaiting_capture(self) -> List[PayPalTransactionORM]:
        """Sessions whose money is only held: their order must still ship (capture) or be cancelled (release)."""
        return self.db.query(PayPalTransactionORM).filter(PayPalTransactionORM.status == "AUTHORIZED").all()

    def in_progress(self, max_age_seconds: int = 3 * 3600) -> List[PayPalTransactionORM]:
        """Sessions started recently and not finished: the customer may be paying right now."""
        since = utc_now() - timedelta(seconds=max_age_seconds)
        return (
            self.db.query(PayPalTransactionORM)
            .filter(PayPalTransactionORM.status == "CREATED", PayPalTransactionORM.created_at >= since)
            .all()
        )

    def unsettled_of_user(self, user_id: int) -> List[PayPalTransactionORM]:
        """Sessions of ``user_id`` whose money was taken but that have neither an order nor a refund."""
        return (
            self.db.query(PayPalTransactionORM)
            .filter(PayPalTransactionORM.user_id == user_id, PayPalTransactionORM.status.in_(UNSETTLED_PAID_STATUSES))
            .all()
        )

    def delete_of_user(self, user_id: int) -> int:
        """Remove the sessions (and their PII) of a deleted user; captured-but-unsettled ones are reported."""
        query = self.db.query(PayPalTransactionORM).filter(PayPalTransactionORM.user_id == user_id)
        for tx in query.filter(PayPalTransactionORM.status.in_(UNSETTLED_PAID_STATUSES)):
            logger.critical(
                "Deleted user %s had PayPal session %s (%s, capture %s) paid but not settled. Manual refund required.",
                user_id, tx.paypal_order_id, tx.status, tx.capture_id,
            )
        return int(query.delete(synchronize_session=False) or 0)

    def redact_stale_pii(self, cutoff: datetime, dispute_cutoff: Optional[datetime] = None) -> int:
        """Anonymize delivery data and notes of unpaid, settled or (later) disputed sessions older than the cutoffs."""
        updated = (
            self.db.query(PayPalTransactionORM)
            .filter(PayPalTransactionORM.status.in_(REDACTABLE_STATUSES), PayPalTransactionORM.created_at < cutoff)
            .update({"shipping_info": {}, "customer_notes": None}, synchronize_session=False)
        )
        if dispute_cutoff is not None:
            updated = (updated or 0) + (
                self.db.query(PayPalTransactionORM)
                .filter(PayPalTransactionORM.status.in_(LATE_REDACTABLE_STATUSES), PayPalTransactionORM.created_at < dispute_cutoff)
                .update({"shipping_info": {}, "customer_notes": None}, synchronize_session=False)
            )
        return int(updated or 0)

    def add(self, tx: PayPalTransactionORM) -> PayPalTransactionORM:
        self.db.add(tx)
        return tx

    def commit(self) -> None:
        self.db.commit()

    def rollback(self) -> None:
        self.db.rollback()


def redact_stale_pii_periodically(
    repo: PayPalTransactionRepository, clock: Callable[[], float] = time.monotonic,
) -> int:
    """Run ``redact_stale_pii`` at most once per interval per process (no scheduler in the core).

    Never fails the caller: a redaction error is logged and rolled back.
    """
    global _last_redaction
    now = clock()
    with _redaction_lock:
        if _last_redaction and now - _last_redaction < PII_REDACTION_INTERVAL_SECONDS:
            return 0
        _last_redaction = now
    try:
        count = repo.redact_stale_pii(utc_now() - PII_RETENTION, utc_now() - DISPUTE_PII_RETENTION)
        repo.commit()
        return count
    except Exception as exc:  # pragma: no cover - defensive
        logger.error("PayPal PII redaction failed: %s", exc)
        repo.rollback()
        return 0
