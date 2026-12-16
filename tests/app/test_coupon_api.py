"""쿠폰 API의 겉으로 드러나는 동작. 한 번에 한 요청씩 보내는 흐름이라, 어떻게 구현했든 지켜야 하는 약속만 담았다."""

import pytest

from tests.app.conftest import ADMIN


def issue(client, user, event_id=1):
    return client.post(f"/api/events/{event_id}/issue", json={"user_id": user}, headers=ADMIN)


def test_health(client):
    assert client.get("/health").json() == {"status": "ok"}


def test_event_info_shape(client, make_event):
    make_event(total=5)
    body = client.get("/api/events/1").json()
    assert set(body) == {"id", "name", "total_quantity", "remaining_quantity", "open_at"}
    assert body["total_quantity"] == 5 and body["remaining_quantity"] == 5


def test_unknown_event_is_404(client):
    assert client.get("/api/events/999").status_code == 404
    response = issue(client, "u1", event_id=999)
    assert response.status_code == 404 and response.json()["detail"] == "EVENT_NOT_FOUND"


def test_issue_returns_201_and_the_coupon(client, make_event):
    make_event()
    response = issue(client, "alice")
    assert response.status_code == 201
    body = response.json()
    assert set(body) == {"coupon_id", "event_id", "user_id", "issued_at"}
    assert body["user_id"] == "alice" and body["event_id"] == 1


def test_issuing_reduces_the_remaining_quantity_by_one_each_time(client, make_event):
    make_event(total=3)
    for expected, user in enumerate(["a", "b", "c"], start=1):
        assert issue(client, user).status_code == 201
        assert client.get("/api/events/1").json()["remaining_quantity"] == 3 - expected


def test_the_same_user_cannot_get_a_second_coupon(client, make_event):
    make_event()
    assert issue(client, "alice").status_code == 201
    second = issue(client, "alice")
    assert second.status_code == 409 and second.json()["detail"] == "ALREADY_ISSUED"
    assert client.get("/api/events/1").json()["remaining_quantity"] == 2, "거절된 요청은 수량을 줄이지 않는다"


def test_sold_out_is_409_and_nothing_more_is_issued(client, make_event):
    make_event(total=2)
    assert [issue(client, user).status_code for user in ("a", "b")] == [201, 201]
    third = issue(client, "c")
    assert third.status_code == 409 and third.json()["detail"] == "SOLD_OUT"
    stats = client.get("/api/admin/stats/1", headers=ADMIN).json()
    assert stats["issued_count"] == 2 and stats["over_issued"] is False


def test_events_do_not_share_coupons(client, make_event):
    make_event(event_id=1, total=1)
    make_event(event_id=2, total=1)
    assert issue(client, "alice", event_id=1).status_code == 201
    assert issue(client, "alice", event_id=2).status_code == 201, "같은 사용자도 다른 이벤트에서는 받을 수 있다"


def test_not_open_yet_is_403(client, make_event):
    make_event(opens_in_minutes=30)
    response = issue(client, "alice")
    assert response.status_code == 403 and response.json()["detail"] == "NOT_OPEN_YET"


@pytest.mark.parametrize("body", [{}, {"user_id": ""}, {"user_id": "x" * 101}, {"user": "alice"}])
def test_invalid_issue_requests_are_422(client, make_event, body):
    make_event()
    assert client.post("/api/events/1/issue", json=body, headers=ADMIN).status_code == 422


def test_admin_stats_shape_and_counts(client, make_event):
    make_event(total=3)
    issue(client, "a")
    issue(client, "b")
    stats = client.get("/api/admin/stats/1", headers=ADMIN).json()
    assert {"total_quantity", "issued_count", "over_issued", "duplicate_users", "db_pool_in_use", "avg_response_ms_1m"} <= set(stats)
    assert stats["total_quantity"] == 3 and stats["issued_count"] == 2
    assert stats["over_issued"] is False and stats["duplicate_users"] == 0


def test_admin_endpoints_require_the_token(client, make_event):
    make_event()
    for method, path in (("get", "/api/admin/stats/1"), ("post", "/api/admin/reset/1")):
        assert getattr(client, method)(path).status_code == 403
        assert getattr(client, method)(path, headers={"X-Admin-Token": "wrong"}).status_code == 403
        assert getattr(client, method)(path, headers=ADMIN).status_code == 200


def test_reset_clears_issued_coupons_and_restores_the_quantity(client, make_event):
    make_event(total=3)
    issue(client, "a")
    issue(client, "b")
    reset = client.post("/api/admin/reset/1", headers=ADMIN)
    assert reset.status_code == 200 and reset.json()["issued_count"] == 0
    event = client.get("/api/events/1").json()
    assert event["remaining_quantity"] == 100 and event["total_quantity"] == 100
    assert issue(client, "a").status_code == 201, "초기화 뒤에는 같은 사용자가 다시 받을 수 있다"


def test_stats_for_an_unknown_event_is_404(client):
    assert client.get("/api/admin/stats/999", headers=ADMIN).status_code == 404
