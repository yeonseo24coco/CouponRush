"""쿠폰 발급/조회 API."""

from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import issuing_user
from app.database import SessionLocal
from app.models import CouponEvent, IssuedCoupon
from app.schemas import EventResponse, IssueRequest, IssueResponse

router = APIRouter(prefix="/api/events", tags=["events"])


def _get_event(db: Session, event_id: int, lock: bool = False) -> CouponEvent:
    event = db.get(CouponEvent, event_id, with_for_update=lock)
    if event is None:
        raise HTTPException(404, detail="EVENT_NOT_FOUND")
    return event


# 세션을 Depends로 받지 않고 함수 안에서 열고 닫는다. Depends로 받으면 응답을 만드는 동안에도
# 커넥션을 쥐고 있어, 작은 풀과 스레드풀이 서로를 기다리며 pool_timeout까지 멈춘다.
# async def가 아니라 def: 스레드풀에서 실행되어 worker 안에서도 요청이 겹친다.
@router.post("/{event_id}/issue", response_model=IssueResponse, status_code=201)
def issue_coupon(event_id: int, body: IssueRequest, request: Request):
    # 누가 받는지는 요청 본문이 아니라 로그인 세션으로 정한다. 확인을 끝낸 뒤에 아래 세션을 연다.
    user_id = issuing_user(request, body.user_id)

    with SessionLocal() as db:
        # 이벤트 행을 잠가 같은 이벤트의 발급 요청을 직렬화한다.
        # 중복 확인과 INSERT 사이에 다른 요청이 끼어들어 같은 사용자에게 두 번 발급되는 것을 막는다.
        event = _get_event(db, event_id, lock=True)

        if datetime.now(timezone.utc) < event.open_at:
            raise HTTPException(403, detail="NOT_OPEN_YET")

        already_issued = db.scalars(
            select(IssuedCoupon)
            .where(IssuedCoupon.event_id == event_id, IssuedCoupon.user_id == user_id)
            .limit(1)
        ).first()
        if already_issued is not None:
            raise HTTPException(409, detail="ALREADY_ISSUED")

        if event.remaining_quantity <= 0:
            raise HTTPException(409, detail="SOLD_OUT")

        event.remaining_quantity = event.remaining_quantity - 1
        coupon = IssuedCoupon(event_id=event_id, user_id=user_id)
        db.add(coupon)
        db.commit()
        db.refresh(coupon)

        return IssueResponse(
            coupon_id=coupon.id,
            event_id=coupon.event_id,
            user_id=coupon.user_id,
            issued_at=coupon.issued_at,
        )


@router.get("/{event_id}", response_model=EventResponse)
def get_event(event_id: int):
    with SessionLocal() as db:
        return EventResponse.model_validate(_get_event(db, event_id), from_attributes=True)
