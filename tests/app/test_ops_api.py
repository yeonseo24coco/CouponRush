"""화면용 읽기 API: 내 쿠폰, 운영 요약, Agent 대화."""

import json
from datetime import datetime, timezone

import pytest

from app.config import settings
from tests.app.conftest import ADMIN


@pytest.fixture
def ops_client(client, session_factory, monkeypatch, tmp_path):
    import app.routers.ops as ops

    monkeypatch.setattr(ops, "SessionLocal", session_factory)
    monkeypatch.setattr(settings, "a2a_log_file", str(tmp_path / "a2a.jsonl"))
    monkeypatch.setattr(settings, "zabbix_url", "")
    return client


def write_log(tmp_path, *entries):
    (tmp_path / "a2a.jsonl").write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in entries) + "\n", encoding="utf-8")


def now():
    return datetime.now(timezone.utc).isoformat()


def test_my_coupons_lists_only_the_logged_in_user(ops_client, make_event):
    make_event(total=5)
    ops_client.post("/api/events/1/issue", json={"user_id": "bob"}, headers=ADMIN)
    assert ops_client.get("/api/events/1/coupons").status_code == 401
    ops_client.post("/api/auth/signup", json={"username": "alice", "password": "test-pass-1234"})
    ops_client.post("/api/events/1/issue", json={})
    rows = ops_client.get("/api/events/1/coupons", params={"user_id": "bob"}).json()  # 남의 아이디를 넣어도 무시된다
    assert len(rows) == 1 and set(rows[0]) == {"coupon_id", "issued_at"}


def test_summary_needs_no_token_and_reports_counts(ops_client, make_event):
    make_event(total=2)
    ops_client.post("/api/events/1/issue", json={"user_id": "a"}, headers=ADMIN)
    body = ops_client.get("/api/ops/summary/1").json()  # 토큰 없이 읽는다
    assert body["coupon"] == {"total": 2, "issued": 1, "over_issued_by": 0, "duplicate_users": 0}
    assert set(body["performance"]) == {"avg_response_ms_1m", "db_pool_in_use", "db_pool_size"}
    assert body["problems"]["available"] is False and body["problems"]["problems"] == []
    assert body["agents"]["turns"] == 0
    assert ops_client.get("/api/ops/summary/99").status_code == 404


def test_ops_api_has_no_write_methods(ops_client):
    assert ops_client.post("/api/ops/summary/1").status_code == 405
    assert ops_client.delete("/api/ops/conversations").status_code == 405


def test_conversations_are_built_from_the_a2a_log(ops_client, tmp_path):
    report = {"type": "incident_report", "summary": "초과 발급 장애", "coupon_stats": {"issued_count": 994, "duplicate_users": 5}}
    proposal = {"type": "fix_proposal", "branch": "fixer/fix-x", "change_summary": "수정안 준비", "files": ["app/a.py"]}
    write_log(tmp_path,
              {"time": now(), "agent": "watcher", "direction": "out", "peer": "fixer", "context_id": "c-1", "kind": "message", "text": json.dumps(report)},
              {"time": now(), "agent": "watcher", "direction": "in", "peer": "fixer", "context_id": "c-1", "kind": "message", "text": json.dumps(proposal)},
              {"time": now(), "agent": "watcher", "direction": "in", "peer": "fixer", "context_id": "poll", "kind": "poll", "text": "{}"},
              {"time": now(), "agent": "watcher", "event": "llm_usage", "context_id": "c-1", "prompt_tokens": 100, "completion_tokens": 20},
              {"time": now(), "agent": "watcher", "event": "guard", "conversation_id": "c-1", "action": "warn", "reason": "turns", "turns": 2, "tokens_used": 120})
    listing = ops_client.get("/api/ops/conversations").json()["conversations"]
    assert [c["id"] for c in listing] == ["c-1"]  # 폴링은 대화로 세지 않는다
    assert listing[0]["status"] == "진행 중 · 승인 대기" and listing[0]["tokens"] == 120
    detail = ops_client.get("/api/ops/conversations/c-1").json()
    assert detail["messages"][0]["from"] == "Watcher" and detail["messages"][1]["from"] == "Fixer"
    assert detail["messages"][0]["data"]["issued_count"] == 994 and detail["pending_approval"] is True
    assert ops_client.get("/api/ops/conversations/none").status_code == 404


def test_broken_log_lines_are_skipped(ops_client, tmp_path):
    (tmp_path / "a2a.jsonl").write_text('not json\n{"time": "x", "direction": "out", "context_id": "c", "text": "hi"}\n[1]\n', encoding="utf-8")
    assert [c["id"] for c in ops_client.get("/api/ops/conversations").json()["conversations"]] == ["c"]


def test_missing_log_file_gives_an_empty_list(ops_client):
    assert ops_client.get("/api/ops/conversations").json() == {"conversations": []}


def test_admin_stats_still_requires_the_token(ops_client, make_event):
    make_event()
    assert ops_client.get("/api/admin/stats/1").status_code == 403
    assert ops_client.get("/api/admin/stats/1", headers=ADMIN).status_code == 200
