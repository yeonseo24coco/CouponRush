import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from a2a.client import ClientConfig, create_client
from a2a.helpers import get_artifact_text, new_text_message
from a2a.types import Role, SendMessageRequest, TaskState

from agents.common import protocol
from agents.common.a2a_log import A2ALog
from agents.common.guard import GuardConfig
from agents.common.llm import LLMReply, ToolCall
from agents.watcher import reporter
from agents.watcher.executor import WatcherDeps
from agents.watcher.incidents import IncidentTracker
from agents.watcher.server import Settings, agent_card, create_app

PROBLEMS = [
    {"name": "Coupon over-issued", "severity": "high", "since": "2026-12-15T06:27:31+00:00"},
    {"name": "Issue API average response is slow", "severity": "warning", "since": "2026-12-15T06:27:41+00:00"},
]


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


# ---- IncidentTracker -------------------------------------------------------------


def test_tracker_opens_waits_for_settle_then_reports():
    clock = Clock()
    tracker = IncidentTracker(settle_s=45, clock=clock)
    assert tracker.update([]) is None
    assert tracker.update(PROBLEMS[:1]) == "opened"
    assert tracker.needs_report() is None, "아직 안정되지 않았다"
    clock.now += 46
    incident = tracker.needs_report()
    assert incident is not None and incident.key.endswith("#1")
    incident.report = {"incident_id": incident.key}
    assert tracker.needs_report() is None
    assert tracker.undelivered([]) is incident
    assert tracker.undelivered([incident.key]) is None


def test_tracker_change_bumps_revision_and_clears_the_report():
    clock = Clock()
    tracker = IncidentTracker(settle_s=10, clock=clock)
    tracker.update(PROBLEMS[:1])
    first = tracker.current
    first.report = {"x": 1}
    assert tracker.update(PROBLEMS[:1]) is None, "같은 목록이면 변화 없음"
    assert tracker.update(PROBLEMS) == "changed"
    assert tracker.current is first and first.revision == 2 and first.report is None
    clock.now += 11
    assert tracker.needs_report() is first


def test_tracker_resolves_and_starts_a_new_incident_later():
    tracker = IncidentTracker(settle_s=0, clock=Clock())
    tracker.update(PROBLEMS[:1])
    first_id = tracker.current.id
    assert tracker.update([]) == "resolved" and tracker.current is None
    assert tracker.history[0].status == "resolved"
    tracker.update(PROBLEMS[:1])
    assert tracker.current.id != first_id


def test_tracker_retries_a_failed_report_later():
    clock = Clock()
    tracker = IncidentTracker(settle_s=0, clock=clock)
    tracker.update(PROBLEMS[:1])
    incident = tracker.needs_report()
    incident.report_failed_at = clock.now
    assert tracker.needs_report(retry_after_s=60) is None
    clock.now += 61
    assert tracker.needs_report(retry_after_s=60) is incident


# ---- 판정 ---------------------------------------------------------------------------


def stats(issued, over, dup, when="2026-12-15T07:00:00+00:00"):
    def field(value):
        return {"value": str(value), "collected_at": when}

    return {"issued_count": field(issued), "over_issued": field(over), "duplicate_users": field(dup),
            "db_pool_in_use": field(0), "avg_response_ms_1m": field(300)}


@pytest.mark.parametrize(
    "issued,over,dup,problems,verdict",
    [
        (100, 0, 0, [], "resolved"),
        (848, 1, 0, ["Coupon over-issued"], "still_failing"),
        (100, 0, 3, ["Duplicate coupons issued"], "still_failing"),
        (100, 1, 0, [], "still_failing"),
        (0, 0, 0, [], "inconclusive"),
        (37, 0, 0, [], "inconclusive"),
        (100, 0, 0, ["Coupon over-issued"], "inconclusive"),
    ],
)
def test_evaluate_verdicts(issued, over, dup, problems, verdict):
    result = reporter.evaluate(stats(issued, over, dup), problems, expected_total=100)
    assert result["verdict"] == verdict and result["resolved"] is (verdict == "resolved")


def test_evaluate_handles_missing_values():
    assert reporter.evaluate({}, [], 100)["verdict"] == "inconclusive"


class FakeMCP:
    def __init__(self, stats_sequence, problems=None):
        self.stats_sequence = list(stats_sequence)
        self.problems = problems if problems is not None else []
        self.calls = []

    async def call(self, tool, arguments=None):
        self.calls.append((tool, arguments))
        if tool == "get_coupon_stats":
            value = self.stats_sequence.pop(0) if len(self.stats_sequence) > 1 else self.stats_sequence[0]
            return {"host": "coupon-server", "stats": value}
        if tool == "get_active_problems":
            return {"host": "coupon-server", "total": len(self.problems), "problems": self.problems}
        if tool == "get_container_status":
            return {"host": "coupon-server", "total": 2, "needs_attention": 1, "containers": [
                {"container": "couponrush-app-1", "service": "app", "status": "restarting", "restart_count": 4,
                 "attention": ["status=restarting", "restarted 4 times"]},
                {"container": "couponrush-postgres-1", "service": "postgres", "status": "running", "attention": []}]}
        if tool == "get_host_summary":
            return {"cpu_util_pct": "7", "memory_util_pct": "60", "postgres_connections": "13",
                    "health_response_s": "0.002", "containers": [{"name": "app", "status": "running"}, {"name": "db", "status": None}]}
        if tool == "get_item_history":
            return {"key": arguments["item_key"], "summary": {"min": 1, "max": 2, "avg": 1.5}}
        raise AssertionError(tool)


def test_verify_waits_for_a_fresh_sample():
    old = stats(100, 0, 0, "2026-12-15T06:00:00+00:00")
    new = stats(100, 0, 0, "2026-12-15T09:00:00+00:00")
    mcp = FakeMCP([old, old, new])
    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)

    requested_at = datetime(2026, 12, 15, 8, 0, tzinfo=timezone.utc).timestamp()
    result = asyncio.run(reporter.verify(mcp, 100, requested_at, wait_s=60, sleep=sleep))
    assert result["fresh_sample"] and result["verdict"] == "resolved" and len(sleeps) == 2


def test_verify_gives_up_waiting_and_says_so():
    old = stats(100, 0, 0, "2026-12-15T06:00:00+00:00")
    clock = iter(range(0, 1000, 10))
    result = asyncio.run(
        reporter.verify(FakeMCP([old]), 100, requested_at=9e9, wait_s=25, sleep=lambda s: asyncio.sleep(0),
                        now=lambda: float(next(clock)))
    )
    assert result["fresh_sample"] is False


# ---- 보고서 (가짜 LLM) ---------------------------------------------------------------------


class ScriptedLLM:
    def __init__(self, replies):
        self.replies = list(replies)
        self.seen_messages = []

    async def chat(self, messages, tools=None):
        self.seen_messages.append((list(messages), tools))
        return self.replies.pop(0)


def make_incident():
    tracker = IncidentTracker(settle_s=0, clock=Clock())
    tracker.update(PROBLEMS)
    return tracker.current


def test_build_report_uses_tools_then_parses_json():
    call = ToolCall("c1", "get_item_history", {"item_key": "coupon.issued_count", "minutes": 5})
    llm = ScriptedLLM([
        LLMReply(content="", tool_calls=[call], message={"role": "assistant", "content": "", "tool_calls": []}),
        LLMReply(content='설명 {"summary": "발급 수가 총 수량을 넘었습니다.", "symptoms": ["issued_count 848 > 100"]} 끝',
                 message={"role": "assistant", "content": "x"}),
    ])
    mcp = FakeMCP([stats(848, 1, 0)])
    report = asyncio.run(reporter.build_report(make_incident(), mcp, llm, "haiku"))
    assert report["summary"].startswith("발급 수가") and report["symptoms"] == ["issued_count 848 > 100"]
    assert ("get_item_history", {"item_key": "coupon.issued_count", "minutes": 5}) in mcp.calls
    assert report["host"]["containers_not_running"] == ["db"] and report["reported_by"] == "haiku"
    # 도구 결과가 LLM에게 돌아갔다
    assert any(m.get("role") == "tool" for m in llm.seen_messages[-1][0])


def test_build_report_survives_bad_llm_output_and_tool_errors():
    bad_call = ToolCall("c1", "delete_everything", {})
    llm = ScriptedLLM([
        LLMReply(content="", tool_calls=[bad_call], message={"role": "assistant", "content": ""}),
        LLMReply(content="JSON이 아닌 답", message={"role": "assistant", "content": "JSON이 아닌 답"}),
    ])
    report = asyncio.run(reporter.build_report(make_incident(), FakeMCP([stats(5, 0, 0)]), llm))
    assert report["summary"] == "JSON이 아닌 답" and report["symptoms"] == []
    tool_message = next(m for m in llm.seen_messages[-1][0] if m.get("role") == "tool")
    assert "unknown tool" in tool_message["content"]


def test_build_report_stops_after_the_tool_round_limit():
    looping = ToolCall("c", "get_coupon_stats", {})
    replies = [LLMReply(content="", tool_calls=[looping], message={"role": "assistant", "content": ""})
               for _ in range(reporter.MAX_TOOL_ROUNDS)]
    replies.append(LLMReply(content='{"summary": "ok", "symptoms": []}', message={"role": "assistant", "content": "ok"}))
    llm = ScriptedLLM(replies)
    report = asyncio.run(reporter.build_report(make_incident(), FakeMCP([stats(1, 0, 0)]), llm))
    assert report["summary"] == "ok"
    assert llm.seen_messages[-1][1] is None, "마지막 라운드에는 도구를 주지 않는다"


# ---- A2A 서버 전체 (메모리 안에서) -----------------------------------------------------------


TOKEN = "test-token-123456"


def build_app(tmp_path, mcp=None, tracker=None, logs=None, narrator_replies=None, validate_outgoing=True, **guard_overrides):
    settings = Settings(
        mcp_url="x", logs_mcp_url="y", token=TOKEN, public_url="http://watcher.test/a2a/", port=9100, poll_s=30, settle_s=0,
        expected_total=100, owner_wait_s=1, approve_file=str(tmp_path / "APPROVE"), log_path=str(tmp_path / "a2a.jsonl"),
    )
    guard_config = GuardConfig(**{"min_interval_s": 0, "max_per_minute": None, "owner_check_every": None,
                                  "stop_file": str(tmp_path / "STOP"), **guard_overrides})
    log = A2ALog(settings.log_path, "watcher")
    tracker = tracker or IncidentTracker(settle_s=0, clock=Clock())
    narrator = ScriptedLLM(narrator_replies or [LLMReply(content="지표가 정상입니다.", message={"role": "assistant", "content": "x"})] * 10)

    async def no_sleep(_):
        return None

    deps = WatcherDeps(mcp=mcp or FakeMCP([stats(100, 0, 0, "2099-01-01T00:00:00+00:00")]), tracker=tracker, log=log,
                       guard_config=guard_config, make_llm=lambda guard: narrator, expected_total=100,
                       approve_file=settings.approve_file, owner_wait_s=1, environ={}, sleep=no_sleep, verify_wait_s=0, logs_mcp=logs, validate_outgoing=validate_outgoing)
    return create_app(settings, deps, run_monitor=False), settings, tracker


def proposal(branch="fixer/a", incident_id="inc-1#1", **overrides):
    """스키마에 맞는 fix_proposal 메시지."""
    fields = {"incident_id": incident_id, "branch": branch, "root_cause": f"원인 설명입니다 ({branch})",
              "change_summary": f"변경 요약입니다 ({branch})", "files": ["app/main.py"], **overrides}
    return protocol.encode("fix_proposal", **fields)


class Fixer:
    def __init__(self, app, settings, token=TOKEN):
        self.app, self.settings, self.token = app, settings, token
        self.context_id = None

    async def __aenter__(self):
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://watcher.test", headers=headers)
        self.client = await create_client(agent=agent_card(self.settings), client_config=ClientConfig(streaming=False, httpx_client=self.http))
        return self

    async def __aexit__(self, *exc):
        await self.client.close()
        await self.http.aclose()

    async def say(self, text, keep_context=True):
        message = new_text_message(text, role=Role.ROLE_USER, context_id=self.context_id if keep_context else None)
        async for chunk in self.client.send_message(SendMessageRequest(message=message)):
            if chunk.HasField("task"):
                task = chunk.task
                if keep_context:
                    self.context_id = self.context_id or task.context_id
                reply = "".join(get_artifact_text(a) for a in task.artifacts)
                return TaskState.Name(task.status.state), protocol.decode(reply) or reply
        raise AssertionError("no task returned")


def run(coro):
    return asyncio.run(coro)


def tracker_with_report(report_extra=None):
    tracker = IncidentTracker(settle_s=0, clock=Clock())
    tracker.update(PROBLEMS)
    tracker.current.report = {"incident_id": tracker.current.key, "summary": "발급 수 초과", "symptoms": ["848 > 100"],
                              **(report_extra or {})}
    return tracker


def test_agent_card_is_public_but_rpc_needs_the_token(tmp_path):
    app, settings, _ = build_app(tmp_path)

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://watcher.test") as http:
            card = await http.get("/.well-known/agent-card.json")
            denied = await http.post("/a2a/", json={})
            wrong = await http.post("/a2a/", json={}, headers={"Authorization": "Bearer nope"})
            return card, denied, wrong

    card, denied, wrong = run(go())
    assert card.status_code == 200 and "Zabbix Watcher" in card.text
    assert denied.status_code == 401 and wrong.status_code == 401


def test_poll_without_incident_answers_without_an_llm(tmp_path):
    app, settings, _ = build_app(tmp_path)

    async def go():
        async with Fixer(app, settings) as fixer:
            return await fixer.say(protocol.encode("poll", seen=[]), keep_context=False)

    state, reply = run(go())
    assert state == "TASK_STATE_COMPLETED" and reply["type"] == "no_incident" and reply["open"] == 0


def test_poll_delivers_the_report_once(tmp_path):
    tracker = tracker_with_report()
    app, settings, _ = build_app(tmp_path, tracker=tracker)

    async def go():
        async with Fixer(app, settings) as fixer:
            first = await fixer.say(protocol.encode("poll", seen=[]))
            key = first[1]["incident_id"]
            second = await fixer.say(protocol.encode("poll", seen=[key]), keep_context=False)
            return first, second

    (state, report), (_, again) = run(go())
    assert report["type"] == "incident_report" and report["summary"] == "발급 수 초과"
    assert again["type"] == "no_incident" and again["open"] == 1


def test_full_conversation_fix_proposal_then_verify_then_end(tmp_path):
    tracker = tracker_with_report()
    app, settings, _ = build_app(tmp_path, tracker=tracker)

    async def go():
        async with Fixer(app, settings) as fixer:
            report = (await fixer.say(protocol.encode("poll", seen=[])))[1]
            ack = await fixer.say(proposal("fixer/abc", incident_id=report["incident_id"]))
            verdict = await fixer.say(protocol.encode("verify_request", incident_id=report["incident_id"]))
            closing = await fixer.say("모두 확인했습니다 [END]")
            return ack, verdict, closing

    ack, (state, verdict), closing = run(go())
    assert ack[1]["type"] == "ack" and ack[1]["branch"] == "fixer/abc"
    assert state == "TASK_STATE_COMPLETED" and verdict["type"] == "verify_result"
    assert verdict["verdict"] == "resolved" and verdict["resolved"] is True and verdict["notes"] == "지표가 정상입니다."
    assert closing[1] == {"type": "ack", "closed": True}


def test_verify_reports_a_failed_fix(tmp_path):
    app, settings, tracker = build_app(tmp_path, mcp=FakeMCP([stats(848, 1, 0, "2099-01-01T00:00:00+00:00")], problems=[{"name": "Coupon over-issued"}]),
                                       tracker=tracker_with_report())

    async def go():
        async with Fixer(app, settings) as fixer:
            await fixer.say(protocol.encode("poll", seen=[]))
            return await fixer.say(protocol.encode("verify_request", incident_id="x"))

    _, verdict = run(go())
    assert verdict["verdict"] == "still_failing" and verdict["resolved"] is False


def test_greetings_are_ignored_and_unknown_messages_fail(tmp_path):
    app, settings, _ = build_app(tmp_path, tracker=tracker_with_report())

    async def go():
        async with Fixer(app, settings) as fixer:
            await fixer.say(protocol.encode("poll", seen=[]))
            return await fixer.say("안녕하세요"), await fixer.say("원인이 무엇인지 알려 주세요, 자유 문장입니다")

    ignored, unknown = run(go())
    assert ignored[0] == "TASK_STATE_COMPLETED" and ignored[1]["ignored"] == "trivial_message"
    assert unknown[0] == "TASK_STATE_FAILED" and "unrecognized" in unknown[1]["error"]


def test_conversation_stops_at_the_turn_limit(tmp_path):
    app, settings, _ = build_app(tmp_path, tracker=tracker_with_report(), max_turns=3, similarity_threshold=None)

    async def go():
        async with Fixer(app, settings) as fixer:
            await fixer.say(protocol.encode("poll", seen=[]))  # 턴 1 (보고)
            first = await fixer.say(proposal("fixer/a"))  # 받음 2, 응답 3
            second = await fixer.say(proposal("fixer/b"))
            return first, second

    first, second = run(go())
    assert first[0] == "TASK_STATE_COMPLETED"
    assert second[0] == "TASK_STATE_FAILED" and second[1]["stopped"] == "max_turns"


def test_owner_check_waits_for_the_approve_file(tmp_path):
    app, settings, _ = build_app(tmp_path, tracker=tracker_with_report(), owner_check_every=2, similarity_threshold=None)
    (tmp_path / "APPROVE").write_text("")

    async def go():
        async with Fixer(app, settings) as fixer:
            await fixer.say(protocol.encode("poll", seen=[]))  # 턴 1
            first = await fixer.say(proposal("fixer/a"))  # 턴 2 받음 -> 확인 대기 -> 승인
            return first

    state, reply = run(go())
    assert state == "TASK_STATE_COMPLETED" and reply["type"] == "ack"
    assert not (tmp_path / "APPROVE").exists(), "APPROVE 파일은 한 번 쓰면 지워진다"
    events = [json.loads(line) for line in (tmp_path / "a2a.jsonl").read_text(encoding="utf-8").splitlines()]
    assert any(e.get("event") == "owner_check_waiting" for e in events)


def test_owner_check_without_approval_stops(tmp_path):
    app, settings, _ = build_app(tmp_path, tracker=tracker_with_report(), owner_check_every=2, similarity_threshold=None)

    async def go():
        async with Fixer(app, settings) as fixer:
            await fixer.say(protocol.encode("poll", seen=[]))
            return await fixer.say(proposal("fixer/a"))

    state, reply = run(go())
    assert state == "TASK_STATE_FAILED" and reply["stopped"] == "owner_declined"


def test_stop_file_halts_the_conversation(tmp_path):
    app, settings, _ = build_app(tmp_path, tracker=tracker_with_report())

    async def go():
        async with Fixer(app, settings) as fixer:
            await fixer.say(protocol.encode("poll", seen=[]))
            (tmp_path / "STOP").write_text("")
            return await fixer.say(proposal("fixer/a"))

    state, reply = run(go())
    assert state == "TASK_STATE_FAILED" and reply["stopped"] == "emergency_stop"


def test_poll_rate_limit_rejects_and_recovers(tmp_path):
    app, settings, _ = build_app(tmp_path, max_per_minute=2)

    async def go():
        async with Fixer(app, settings) as fixer:
            return [await fixer.say(protocol.encode("poll", seen=[]), keep_context=False) for _ in range(3)]

    states = [state for state, _ in run(go())]
    assert states == ["TASK_STATE_COMPLETED", "TASK_STATE_COMPLETED", "TASK_STATE_REJECTED"]


def test_every_message_is_logged_with_secrets_masked(tmp_path):
    app, settings, _ = build_app(tmp_path, tracker=tracker_with_report())

    async def go():
        async with Fixer(app, settings) as fixer:
            await fixer.say(protocol.encode("poll", seen=[]))
            await fixer.say(proposal("fixer/a", root_cause="token=abcdef1234567890abcdef 가 로그에 보입니다"))

    run(go())
    lines = [json.loads(x) for x in (tmp_path / "a2a.jsonl").read_text(encoding="utf-8").splitlines()]
    messages = [e for e in lines if e.get("direction")]
    assert [m["direction"] for m in messages] == ["in", "out", "in", "out"]
    assert all(m["message_id"] for m in messages)
    assert "abcdef1234567890abcdef" not in json.dumps(lines)


def test_mcp_connection_errors_are_readable():
    from agents.watcher.zabbix_mcp import ZabbixMCP

    with pytest.raises(RuntimeError, match="unreachable"):
        asyncio.run(ZabbixMCP("http://127.0.0.1:1/mcp", timeout=10).call("get_active_problems"))
    with pytest.raises(ValueError, match="not allowed"):
        asyncio.run(ZabbixMCP("http://127.0.0.1:1/mcp").call("host_update"))
