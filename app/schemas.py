from datetime import datetime

from pydantic import BaseModel, Field


class IssueRequest(BaseModel):
    user_id: str | None = Field(default=None, min_length=1, max_length=100)  # 관리자 토큰이 있을 때만 쓰인다


class IssueResponse(BaseModel):
    coupon_id: int
    event_id: int
    user_id: str
    issued_at: datetime


class IssuedCouponItem(BaseModel):
    coupon_id: int
    issued_at: datetime


class EventResponse(BaseModel):
    id: int
    name: str
    total_quantity: int
    remaining_quantity: int
    open_at: datetime


class StatsResponse(BaseModel):
    total_quantity: int
    issued_count: int
    over_issued: bool
    duplicate_users: int


class MonitoringStatsResponse(StatsResponse):
    db_pool_in_use: int = Field(
        description="worker 기준: 이 요청을 처리한 worker 1개의 체크아웃된 DB 커넥션 수"
    )
    avg_response_ms_1m: float = Field(
        description="전체 worker 기준: 최근 1분 발급 API 평균 응답 시간(ms), 요청이 없으면 0"
    )
