"""테이블 생성과 테스트 이벤트 생성. uvicorn을 띄우기 전에 한 번만 실행한다."""

from datetime import datetime, timezone

from app.database import Base, SessionLocal, engine
from app.models import CouponEvent

EVENT_ID = 1


def main() -> None:
    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        if db.get(CouponEvent, EVENT_ID) is None:
            db.add(
                CouponEvent(
                    id=EVENT_ID,
                    name="선착순 100명 테스트 쿠폰",
                    total_quantity=100,
                    remaining_quantity=100,
                    open_at=datetime.now(timezone.utc),
                )
            )
            db.commit()
    engine.dispose()


if __name__ == "__main__":
    main()
