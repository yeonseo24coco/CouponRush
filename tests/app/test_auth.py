"""로그인: 누가 받는지는 서버가 세션으로 정한다."""

import pytest

from tests.app.conftest import ADMIN

PASSWORD = "test-pass-1234"


def signup(client, username="alice"):
    return client.post("/api/auth/signup", json={"username": username, "password": PASSWORD})


def issue(client, **body):
    return client.post("/api/events/1/issue", json=body)


def test_issue_requires_login(client, make_event):
    make_event()
    response = issue(client, user_id="alice")
    assert response.status_code == 401 and response.json()["detail"] == "LOGIN_REQUIRED"


def test_changing_user_id_does_not_give_more_coupons(client, make_event):
    make_event(total=10)
    signup(client)
    assert issue(client, user_id="user_001").json()["user_id"] == "alice"
    for fake in ("user_002", "user_003"):
        response = issue(client, user_id=fake)
        assert response.status_code == 409 and response.json()["detail"] == "ALREADY_ISSUED"
    assert client.get("/api/events/1").json()["remaining_quantity"] == 9


def test_wrong_admin_token_cannot_choose_a_user_id(client, make_event):
    make_event()
    response = client.post("/api/events/1/issue", json={"user_id": "x"}, headers={"X-Admin-Token": "wrong"})
    assert response.status_code == 403


def test_admin_token_can_choose_a_user_id_for_load_tests(client, make_event):
    make_event()
    response = client.post("/api/events/1/issue", json={"user_id": "k6-1"}, headers=ADMIN)
    assert response.status_code == 201 and response.json()["user_id"] == "k6-1"


def test_session_cookie_is_http_only(client):
    cookie = signup(client).headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie


def test_password_is_not_stored_in_plain_text(client, session_factory):
    from app.models import User

    signup(client)
    with session_factory() as db:
        assert PASSWORD not in db.get(User, "alice").password_hash


def test_session_token_is_not_stored_in_plain_text(client, session_factory):
    from app.models import LoginSession

    signup(client)
    token = client.cookies["cr_session"]
    with session_factory() as db:
        assert db.get(LoginSession, token) is None


def test_username_is_unique_regardless_of_case(client):
    assert signup(client, "alice").status_code == 201
    taken = signup(client, "ALICE")
    assert taken.status_code == 409 and taken.json()["detail"] == "USERNAME_TAKEN"


@pytest.mark.parametrize("body", [{"username": "ab", "password": PASSWORD}, {"username": "alice", "password": "short"}, {"username": "a b c", "password": PASSWORD}])
def test_invalid_signup_is_422(client, body):
    assert client.post("/api/auth/signup", json=body).status_code == 422


def test_login_logout(client):
    signup(client)
    client.cookies.clear()
    for body in ({"username": "alice", "password": "wrong-password"}, {"username": "nobody", "password": PASSWORD}):
        response = client.post("/api/auth/login", json=body)
        assert response.status_code == 401 and response.json()["detail"] == "WRONG_CREDENTIALS"
    assert client.post("/api/auth/login", json={"username": "Alice", "password": PASSWORD}).status_code == 200
    assert client.get("/api/auth/me").json() == {"username": "alice"}
    token = client.cookies["cr_session"]
    assert client.post("/api/auth/logout").status_code == 204
    client.cookies.clear()
    client.cookies.set("cr_session", token)  # 로그아웃한 토큰을 다시 들고 와도 안 된다
    assert client.get("/api/auth/me").status_code == 401


def test_expired_session_is_rejected(client, session_factory):
    from datetime import datetime, timedelta, timezone

    from app.models import LoginSession

    signup(client)
    with session_factory() as db:
        db.query(LoginSession).update({"expires_at": datetime.now(timezone.utc) - timedelta(seconds=1)})
        db.commit()
    assert client.get("/api/auth/me").status_code == 401
