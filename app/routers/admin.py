import secrets

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal, engine
from app.metrics import avg_issue_response_ms
from app.models import CouponEvent, IssuedCoupon
from app.schemas import MonitoringStatsResponse, StatsResponse

RESET_QUANTITY = 100


def require_admin(x_admin_token: str = Header(default="")) -> None:
    if not settings.admin_token or not secrets.compare_digest(
        x_admin_token.encode(), settings.admin_token.encode()
    ):
        raise HTTPException(403, detail="FORBIDDEN")


router = APIRouter(
    prefix="/api/admin", tags=["admin"], dependencies=[Depends(require_admin)]
)


def _stats(db: Session, event: CouponEvent) -> StatsResponse:
    issued_count = db.scalar(
        select(func.count())
        .select_from(IssuedCoupon)
        .where(IssuedCoupon.event_id == event.id)
    )
    duplicated = (
        select(IssuedCoupon.user_id)
        .where(IssuedCoupon.event_id == event.id)
        .group_by(IssuedCoupon.user_id)
        .having(func.count() > 1)
        .subquery()
    )
    return StatsResponse(
        total_quantity=event.total_quantity,
        issued_count=issued_count,
        over_issued=issued_count > event.total_quantity,
        duplicate_users=db.scalar(select(func.count()).select_from(duplicated)),
    )


def _get_event(db: Session, event_id: int) -> CouponEvent:
    event = db.get(CouponEvent, event_id)
    if event is None:
        raise HTTPException(404, detail="EVENT_NOT_FOUND")
    return event


@router.get("/stats/{event_id}", response_model=MonitoringStatsResponse)
def stats(event_id: int):
    # stats 자신의 커넥션이 섞이지 않도록 세션을 열기 전에 읽는다.
    pool_in_use = engine.pool.checkedout()
    with SessionLocal() as db:
        counts = _stats(db, _get_event(db, event_id))
    return MonitoringStatsResponse(
        **counts.model_dump(),
        db_pool_in_use=pool_in_use,
        avg_response_ms_1m=avg_issue_response_ms(event_id),
    )


@router.post("/reset/{event_id}", response_model=StatsResponse)
def reset(event_id: int):
    with SessionLocal() as db:
        event = _get_event(db, event_id)
        db.execute(delete(IssuedCoupon).where(IssuedCoupon.event_id == event_id))
        event.total_quantity = RESET_QUANTITY
        event.remaining_quantity = RESET_QUANTITY
        db.commit()
        return _stats(db, event)
