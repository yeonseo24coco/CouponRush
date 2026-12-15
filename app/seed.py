"""테이블 생성, 마이그레이션 적용, 테스트 이벤트 생성. uvicorn을 띄우기 전에 한 번만 실행한다."""

from datetime import datetime, timezone

from app import migrate
from app.database import Base, SessionLocal, engine
from app.logging_config import setup_logging
from app.models import CouponEvent

EVENT_ID = 1


def main() -> None:
    logger = setup_logging()
    logger.info("startup", extra={"fields": {"event": "seed_start"}})
    try:
        Base.metadata.create_all(engine)
        migrate.run(engine)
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
    except Exception as exc:  # DB에 접속하지 못하는 경우 등. 마이그레이션 실패는 migrate가 직접 남긴다.
        logger.error(
            "startup", extra={"fields": {"event": "seed_failed", "error": f"{type(exc).__name__}: {exc}"[:500]}}
        )
        raise
    logger.info("startup", extra={"fields": {"event": "seed_done"}})
    engine.dispose()


if __name__ == "__main__":
    main()
