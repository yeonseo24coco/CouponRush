"""운영·Agent 화면용 읽기 전용 API. 값을 바꾸는 요청은 없고, 관리자 토큰도 쓰지 않는다."""

from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import select

from app import agent_log, zabbix_view
from app.auth import current_username
from app.config import settings
from app.database import SessionLocal, engine
from app.metrics import avg_issue_response_ms
from app.models import CouponEvent, IssuedCoupon
from app.routers.admin import _stats
from app.schemas import IssuedCouponItem

ops = APIRouter(prefix="/api/ops", tags=["ops"])
coupons = APIRouter(prefix="/api/events", tags=["events"])


@ops.get("/summary/{event_id}")
def summary(event_id: int):
    pool_in_use = engine.pool.checkedout()  # 세션을 열기 전에 읽는다
    with SessionLocal() as db:
        event = db.get(CouponEvent, event_id)
        if event is None:
            raise HTTPException(404, detail="EVENT_NOT_FOUND")
        counts = _stats(db, event)
    entries = agent_log.read_entries(settings.a2a_log_path)
    conversations = agent_log.build(entries)
    return {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "coupon": {
            "total": counts.total_quantity, "issued": counts.issued_count,
            "over_issued_by": max(0, counts.issued_count - counts.total_quantity),
            "duplicate_users": counts.duplicate_users,
        },
        "performance": {
            "avg_response_ms_1m": avg_issue_response_ms(event_id),
            "db_pool_in_use": pool_in_use, "db_pool_size": settings.db_pool_size + settings.db_max_overflow,
        },
        "problems": zabbix_view.active_problems(),
        "agents": agent_log.agent_states(entries, conversations),
    }


@ops.get("/conversations")
def conversations():
    built = agent_log.build(agent_log.read_entries(settings.a2a_log_path))
    return {"conversations": [agent_log.summary_item(c) for c in reversed(built.values())]}


@ops.get("/conversations/{context_id}")
def conversation(context_id: str):
    built = agent_log.build(agent_log.read_entries(settings.a2a_log_path))
    if context_id not in built:
        raise HTTPException(404, detail="CONVERSATION_NOT_FOUND")
    return agent_log.detail(built[context_id])


@coupons.get("/{event_id}/coupons", response_model=list[IssuedCouponItem])
def my_coupons(event_id: int, request: Request):
    user_id = current_username(request)  # 본인 것만 볼 수 있다
    with SessionLocal() as db:
        rows = db.scalars(
            select(IssuedCoupon).where(IssuedCoupon.event_id == event_id, IssuedCoupon.user_id == user_id)
            .order_by(IssuedCoupon.id).limit(50)
        ).all()
        return [IssuedCouponItem(coupon_id=r.id, issued_at=r.issued_at) for r in rows]
