from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class CouponEvent(Base):
    __tablename__ = "coupon_event"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    total_quantity: Mapped[int]
    remaining_quantity: Mapped[int]
    open_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class IssuedCoupon(Base):
    __tablename__ = "issued_coupon"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("coupon_event.id"))
    user_id: Mapped[str] = mapped_column(String(100))
    issued_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
