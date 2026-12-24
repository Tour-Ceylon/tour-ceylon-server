from datetime import datetime
from decimal import Decimal
from typing import Dict, List, Optional, Tuple
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.payments.models import Payment, PaymentEvent


class PaymentRepository:
    def __init__(self, db: Session):
        self.db = db

    def create(self, **fields) -> Payment:
        payment = Payment(**fields)
        self.db.add(payment)
        self.db.flush()
        return payment

    def get(self, payment_id: UUID, *, lock: bool = False) -> Optional[Payment]:
        stmt = select(Payment).where(Payment.id == payment_id)
        if lock:
            stmt = stmt.with_for_update()
        return self.db.execute(stmt).scalar_one_or_none()

    def get_by_order_id(self, order_id: str, *, lock: bool = False) -> Optional[Payment]:
        stmt = select(Payment).where(Payment.order_id == order_id)
        if lock:
            stmt = stmt.with_for_update()
        return self.db.execute(stmt).scalar_one_or_none()

    def get_by_idempotency_key(self, key: str, *, lock: bool = False) -> Optional[Payment]:
        stmt = select(Payment).where(Payment.idempotency_key == key)
        if lock:
            stmt = stmt.with_for_update()
        return self.db.execute(stmt).scalar_one_or_none()

    def get_succeeded_for_target(
        self, target_type: str, target_id: UUID, *, lock: bool = False
    ) -> Optional[Payment]:
        stmt = (
            select(Payment)
            .where(
                Payment.target_type == target_type,
                Payment.target_id == target_id,
                Payment.status.in_(("succeeded", "partially_refunded")),
            )
            .order_by(Payment.created_at.desc())
            .limit(1)
        )
        if lock:
            stmt = stmt.with_for_update()
        return self.db.execute(stmt).scalars().first()

    def has_succeeded_for_target(self, target_type: str, target_id: UUID) -> bool:
        stmt = (
            select(func.count())
            .select_from(Payment)
            .where(
                Payment.target_type == target_type,
                Payment.target_id == target_id,
                Payment.status == "succeeded",
            )
        )
        return self.db.execute(stmt).scalar_one() > 0

    def get_held_for_target(
        self, target_type: str, target_id: UUID, *, lock: bool = False
    ) -> Optional[Payment]:
        """The card hold (status 'authorized') for a booking, if there is one."""
        stmt = (
            select(Payment)
            .where(
                Payment.target_type == target_type,
                Payment.target_id == target_id,
                Payment.status == "authorized",
            )
            .order_by(Payment.created_at.desc())
            .limit(1)
        )
        if lock:
            stmt = stmt.with_for_update()
        return self.db.execute(stmt).scalars().first()

    def list_held(self) -> List[Payment]:
        """Every card hold that is still waiting for the vendor/team."""
        return list(
            self.db.execute(select(Payment).where(Payment.status == "authorized").order_by(Payment.created_at)).scalars()
        )

    def list_events_for_payment(self, payment_id: UUID) -> List[PaymentEvent]:
        stmt = (
            select(PaymentEvent)
            .where(PaymentEvent.payment_id == payment_id)
            .order_by(PaymentEvent.received_at.desc())
        )
        return list(self.db.execute(stmt).scalars().all())

    def add_event(self, **fields) -> PaymentEvent:
        event = PaymentEvent(**fields)
        self.db.add(event)
        self.db.flush()
        return event

    def succeeded_totals(self) -> List[Tuple[str, Decimal, int]]:
        """Net money actually received (succeeded + retained portion of partially_refunded), per currency."""
        net_expr = Payment.amount - func.coalesce(Payment.refunded_amount, 0)
        rows = self.db.execute(
            select(Payment.currency, func.coalesce(func.sum(net_expr), 0), func.count())
            .where(Payment.status.in_(("succeeded", "partially_refunded")))
            .group_by(Payment.currency)
            .order_by(Payment.currency)
        ).all()
        return [(currency, Decimal(str(total)), count) for currency, total, count in rows]

    def summary_breakdown(self) -> Dict[str, List[Tuple[str, Decimal, int]]]:
        """Full per-currency totals for received (net), refunded, held, and chargedback."""
        received = self.succeeded_totals()

        refunded_rows = self.db.execute(
            select(
                Payment.currency,
                func.coalesce(func.sum(func.coalesce(Payment.refunded_amount, Payment.amount)), 0),
                func.count(),
            )
            .where(Payment.status.in_(("refunded", "partially_refunded")))
            .group_by(Payment.currency)
            .order_by(Payment.currency)
        ).all()

        held_rows = self.db.execute(
            select(Payment.currency, func.coalesce(func.sum(Payment.amount), 0), func.count())
            .where(Payment.status == "authorized")
            .group_by(Payment.currency)
            .order_by(Payment.currency)
        ).all()

        cb_rows = self.db.execute(
            select(Payment.currency, func.coalesce(func.sum(Payment.amount), 0), func.count())
            .where(Payment.status == "chargedback")
            .group_by(Payment.currency)
            .order_by(Payment.currency)
        ).all()

        return {
            "received": received,
            "refunded": [(c, Decimal(str(t)), n) for c, t, n in refunded_rows],
            "held": [(c, Decimal(str(t)), n) for c, t, n in held_rows],
            "chargedback": [(c, Decimal(str(t)), n) for c, t, n in cb_rows],
        }

    def list_payments(
        self,
        status: Optional[str],
        page: int,
        page_size: int,
        *,
        search: Optional[str] = None,
        target_type: Optional[str] = None,
        date_from: Optional[datetime] = None,
        date_to: Optional[datetime] = None,
    ) -> Tuple[List[Payment], int]:
        base = select(Payment)
        count = select(func.count()).select_from(Payment)
        if status and status != "all":
            base = base.where(Payment.status == status)
            count = count.where(Payment.status == status)
        if target_type and target_type != "all":
            base = base.where(Payment.target_type == target_type)
            count = count.where(Payment.target_type == target_type)
        if search and search.strip():
            term = f"%{search.strip()}%"
            cond = or_(
                Payment.order_id.ilike(term),
                Payment.provider_payment_id.ilike(term),
            )
            base = base.where(cond)
            count = count.where(cond)
        if date_from is not None:
            base = base.where(Payment.created_at >= date_from)
            count = count.where(Payment.created_at >= date_from)
        if date_to is not None:
            base = base.where(Payment.created_at <= date_to)
            count = count.where(Payment.created_at <= date_to)

        total = self.db.execute(count).scalar_one()
        rows = (
            self.db.execute(
                base.order_by(Payment.created_at.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
            .scalars()
            .all()
        )
        return list(rows), total
