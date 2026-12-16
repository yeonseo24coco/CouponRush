"""앱 단위 시험의 공통 준비. 실제 PostgreSQL 없이 메모리 안의 SQLite로 앱 코드를 시험한다.

이 시험은 Fixer(개발 Agent)가 읽거나 고칠 수 없는 tests/ 에 있고, Fixer가 승인을 요청하기 전에 반드시 통과해야 한다.
"시험을 바꿔서 통과시키는" 일이 없도록 Fixer의 도구는 tests/ 를 읽지도 쓰지도 못한다.
시험은 앱의 겉으로 드러나는 동작(요청과 응답)만 확인하므로, 같은 동작을 지키는 다른 구현으로 고쳐도 통과한다.
"""

import os
import tempfile
from datetime import datetime, timedelta, timezone

import pytest

# 앱을 가져오기 전에 설정을 채운다 (앱은 import 할 때 환경변수를 읽는다).
os.environ.setdefault("POSTGRES_USER", "test")
os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("POSTGRES_DB", "test")
os.environ.setdefault("POSTGRES_HOST", "127.0.0.1")
os.environ.setdefault("POSTGRES_PORT", "1")
os.environ["ADMIN_TOKEN"] = "test-admin-token"
os.environ.setdefault("LOG_FILE", os.path.join(tempfile.mkdtemp(prefix="app-tests-"), "app.log"))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402
from sqlalchemy.types import DateTime, TypeDecorator  # noqa: E402

ADMIN = {"X-Admin-Token": "test-admin-token"}


class UTCDateTime(TypeDecorator):
    """SQLite는 시간대를 저장하지 않아서, 읽을 때 UTC로 간주한다 (PostgreSQL은 시간대를 그대로 돌려준다)."""

    impl = DateTime
    cache_ok = True

    def process_result_value(self, value, dialect):
        return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


@pytest.fixture
def session_factory(monkeypatch):
    from app import models
    from app.database import Base
    import app.auth as auth
    import app.routers.admin as admin
    import app.routers.events as events

    models.CouponEvent.__table__.c.open_at.type = UTCDateTime(timezone=True)
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(events, "SessionLocal", factory)
    monkeypatch.setattr(admin, "SessionLocal", factory)
    monkeypatch.setattr(auth, "SessionLocal", factory)
    return factory


@pytest.fixture
def make_event(session_factory):
    from app.models import CouponEvent

    def make(event_id=1, total=3, remaining=None, opens_in_minutes=-1):
        with session_factory() as db:
            db.add(CouponEvent(
                id=event_id, name=f"event {event_id}", total_quantity=total,
                remaining_quantity=total if remaining is None else remaining,
                open_at=datetime.now(timezone.utc) + timedelta(minutes=opens_in_minutes),
            ))
            db.commit()

    return make


@pytest.fixture
def client(session_factory):
    from fastapi.testclient import TestClient

    from app.main import app

    return TestClient(app)
