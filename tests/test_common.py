import asyncio
import json
from types import SimpleNamespace

import pytest

from agents.common import protocol
from agents.common.a2a_log import A2ALog, redact
from agents.common.a2a_markdown import convert, merge
from agents.common.config import LLMConfig, llm_config, load_env_file, setting
from agents.common.guard import Action, ConversationGuard, GuardConfig, Reason
from agents.common.llm import LLM, LLMStopped

# ---- config ---------------------------------------------------------------------


def test_setting_prefers_agent_prefix_then_common():
    env = {"LLM_MODEL": "common", "FIXER_LLM_MODEL": "strong"}
    assert setting(env, "fixer", "LLM_MODEL") == "strong"
    assert setting(env, "watcher", "LLM_MODEL") == "common"
    assert setting(env, "watcher", "MISSING", "d") == "d"


def test_llm_config_per_agent_models_and_budgets():
    env = {
        "LLM_BASE_URL": "https://x/v1/",
        "LLM_API_KEY": "key-123456",
        "WATCHER_LLM_MODEL": "small",
        "FIXER_LLM_MODEL": "big",
    }
    watcher, fixer = llm_config(env, "watcher"), llm_config(env, "fixer")
    assert (watcher.model, fixer.model) == ("small", "big")
    assert (watcher.token_budget, fixer.token_budget) == (300_000, 500_000)
    assert llm_config({**env, "FIXER_TOKEN_BUDGET": "42"}, "fixer").token_budget == 42


def test_llm_config_reports_missing_and_hides_the_key():
    with pytest.raises(ValueError, match="LLM_API_KEY"):
        llm_config({"LLM_BASE_URL": "u", "LLM_MODEL": "m"}, "watcher")
    assert "key-123456" not in repr(LLMConfig("u", "m", "key-123456", 1))


def test_load_env_file(tmp_path):
    path = tmp_path / ".env.agents"
    path.write_text('# comment\nA=1\nB = "two"\n\nbad line\n', encoding="utf-8")
    assert load_env_file(path) == {"A": "1", "B": "two"}
    assert load_env_file(tmp_path / "missing") == {}


# ---- protocol ----------------------------------------------------------------


def test_protocol_round_trip():
    text = protocol.encode("incident_report", incident_id="i1", symptoms=["a", "한글"])
    assert protocol.decode(text) == {"type": "incident_report", "incident_id": "i1", "symptoms": ["a", "한글"]}
    assert protocol.decode("hello") is None
    assert protocol.decode('{"type": "nope"}') is None
    with pytest.raises(ValueError):
        protocol.encode("nope")


# ---- a2a_log ---------------------------------------------------------------------


def test_redact_hides_secrets():
    token = "a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718"
    text = f'X-Admin-Token: {token} and "api_key": "sk-ant-abcdefghijklmnop" Authorization: Bearer abc.def.ghijklmnop plus {token}'
    cleaned = redact(text, secrets=["my-secret-value"])
    assert token not in cleaned and "sk-ant" not in cleaned and "ghijklmnop" not in cleaned
    assert "[REDACTED]" in cleaned
    assert redact("password is my-secret-value", secrets=["my-secret-value"]) == "password is [REDACTED]"
    assert redact("issued_count 848 of 100") == "issued_count 848 of 100"


def test_a2a_log_writes_jsonl_and_guard_events(tmp_path):
    log = A2ALog(tmp_path / "logs" / "a2a.jsonl", "fixer", secrets=["hunter2-secret"])
    log.record("out", "hello hunter2-secret", context_id="c1", task_id="t1", message_id="m1", peer="watcher")
    guard = ConversationGuard(
        GuardConfig(max_turns=1, min_interval_s=0, max_per_minute=None, owner_check_every=None, stop_file=str(tmp_path / "S")),
        "c1",
        environ={},
        log=log.guard_logger(),
    )
    guard.on_receive("first real message here")
    guard.before_send("second one")
    lines = [json.loads(x) for x in (tmp_path / "logs" / "a2a.jsonl").read_text(encoding="utf-8").splitlines()]
    assert lines[0]["text"] == "hello [REDACTED]" and lines[0]["agent"] == "fixer"
    assert lines[1]["event"] == "guard" and lines[1]["reason"] == "max_turns" and lines[1]["context_id"] == "c1"


# ---- markdown 변환 --------------------------------------------------------------


def write_lines(path, entries):
    path.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in entries) + "\n", encoding="utf-8")


def sample_logs(tmp_path):
    base = "2026-12-15T07:00:{:02d}.000+00:00"
    watcher = [
        {"time": base.format(1), "agent": "watcher", "direction": "in", "peer": "fixer", "kind": "poll", "context_id": "p1", "message_id": "m0", "text": '{"type": "poll"}'},
        {"time": base.format(2), "agent": "watcher", "direction": "out", "peer": "fixer", "kind": "poll_reply", "context_id": "p1", "message_id": "m1", "text": '{"type": "no_incident"}'},
        {"time": base.format(10), "agent": "watcher", "direction": "out", "peer": "fixer", "kind": "message", "context_id": "c1", "message_id": "m2", "state": "TASK_STATE_COMPLETED", "text": '{"type": "incident_report", "incident_id": "i1"}'},
    ]
    fixer = [
        {"time": base.format(1), "agent": "fixer", "direction": "out", "peer": "watcher", "kind": "poll", "context_id": "p1", "message_id": "m0", "text": '{"type": "poll"}'},
        {"time": base.format(10), "agent": "fixer", "direction": "in", "peer": "watcher", "kind": "message", "context_id": "c1", "message_id": "m2", "text": '{"type": "incident_report", "incident_id": "i1"}'},
        {"time": base.format(30), "agent": "fixer", "direction": "out", "peer": "watcher", "kind": "message", "context_id": "c1", "message_id": "m3", "text": "수정 브랜치를 올렸습니다 [END]"},
        {"time": base.format(31), "agent": "fixer", "event": "guard", "context_id": "c1", "action": "stop", "reason": "end_signal", "detail": "sent [END]"},
    ]
    write_lines(tmp_path / "w.jsonl", watcher)
    write_lines(tmp_path / "f.jsonl", fixer)
    return [tmp_path / "w.jsonl", tmp_path / "f.jsonl"]


def test_merge_dedupes_the_same_message(tmp_path):
    from agents.common.a2a_markdown import load

    merged = merge(load(sample_logs(tmp_path)))
    ids = [e["message_id"] for e in merged if e.get("message_id")]
    assert sorted(ids) == ["m0", "m1", "m2", "m3"]
    assert [e["time"] for e in merged] == sorted(e["time"] for e in merged)
    assert next(e for e in merged if e.get("message_id") == "m2")["direction"] == "out"


def test_convert_builds_a_transcript(tmp_path):
    markdown = convert(sample_logs(tmp_path))
    assert "# A2A 대화 기록" in markdown
    assert "Watcher → Fixer" in markdown and "Fixer → Watcher" in markdown
    assert '"incident_id": "i1"' in markdown and "```json" in markdown
    assert "guard" in markdown and "end_signal" in markdown
    assert "열린 장애가 있는지 1회" in markdown
    assert "no_incident" not in markdown, "한가한 폴링은 목록에서 뺀다"
    assert "no_incident" in convert(sample_logs(tmp_path), include_polls=True)


def test_convert_handles_empty_input(tmp_path):
    (tmp_path / "empty.jsonl").write_text("", encoding="utf-8")
    assert "기록이 없습니다" in convert([tmp_path / "empty.jsonl"])


def test_convert_rejects_broken_lines(tmp_path):
    (tmp_path / "bad.jsonl").write_text("not json\n", encoding="utf-8")
    with pytest.raises(ValueError, match="bad.jsonl:1"):
        convert([tmp_path / "bad.jsonl"])


# ---- LLM 래퍼 (가짜 클라이언트) -----------------------------------------------------


class FakeCompletions:
    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        return self.reply


def fake_client(message, usage=(10, 5)):
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason="stop")],
        usage=SimpleNamespace(prompt_tokens=usage[0], completion_tokens=usage[1]),
    )
    completions = FakeCompletions(response)
    return SimpleNamespace(chat=SimpleNamespace(completions=completions)), completions


def test_llm_returns_text_and_counts_tokens(tmp_path):
    client, completions = fake_client(SimpleNamespace(content="hi", tool_calls=None))
    guard = ConversationGuard(GuardConfig(stop_file=str(tmp_path / "S"), token_budget=100), "c", environ={})
    llm = LLM(LLMConfig("u", "m", "k", 100), guard, client)
    reply = asyncio.run(llm.chat([{"role": "user", "content": "x"}]))
    assert reply.content == "hi" and reply.message == {"role": "assistant", "content": "hi"}
    assert guard.tokens_used == 15
    assert "temperature" not in completions.calls[0] and completions.calls[0]["model"] == "m"


def test_llm_parses_tool_calls_and_bad_arguments():
    good = SimpleNamespace(id="1", function=SimpleNamespace(name="read_file", arguments='{"path": "app/main.py"}'))
    bad = SimpleNamespace(id="2", function=SimpleNamespace(name="read_file", arguments="{oops"))
    client, _ = fake_client(SimpleNamespace(content=None, tool_calls=[good, bad]))
    reply = asyncio.run(LLM(LLMConfig("u", "m", "k", 1), None, client).chat([], tools=[{"type": "function"}]))
    assert reply.tool_calls[0].arguments == {"path": "app/main.py"} and reply.tool_calls[0].parse_error is None
    assert reply.tool_calls[1].arguments == {} and "invalid JSON" in reply.tool_calls[1].parse_error
    assert reply.message["tool_calls"][0]["function"]["name"] == "read_file"


def test_llm_refuses_when_budget_is_spent(tmp_path):
    client, completions = fake_client(SimpleNamespace(content="hi", tool_calls=None))
    guard = ConversationGuard(GuardConfig(stop_file=str(tmp_path / "S"), token_budget=10), "c", environ={})
    guard.add_tokens(10)
    with pytest.raises(LLMStopped) as stopped:
        asyncio.run(LLM(LLMConfig("u", "m", "k", 10), guard, client).chat([]))
    assert stopped.value.decision.reason == Reason.TOKEN_BUDGET and stopped.value.decision.action == Action.STOP
    assert completions.calls == [], "예산이 끝났으면 API를 부르지 않는다"


# ---- 보강: 비밀 가리기 패턴, 로그 한 줄 정리, 토큰 사용량 이벤트 -----------------------------------


def test_redact_covers_more_secret_shapes():
    from agents.common.redact import redact as new_redact

    samples = [
        "connect postgresql://coupon:SuperSecretPw1@postgres:5432/coupon failed",
        "ALTER ROLE zbx_monitor WITH PASSWORD 'hunter2-hunter2'",
        "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcDEF123_-xyz",
        'secret=abcd1234efgh and pwd: abcd1234efgh',
        "key sk-ant-api03-abcdefghijklmnop",
    ]
    for text in samples:
        cleaned = new_redact(text)
        assert "[REDACTED]" in cleaned, text
        for leaked in ("SuperSecretPw1", "hunter2-hunter2", "eyJhbGci", "abcd1234efgh", "abcdefghijklmnop"):
            assert leaked not in cleaned, (text, cleaned)
    assert new_redact("issued_count 848 of 100, duration_ms 2823.51") == "issued_count 848 of 100, duration_ms 2823.51"


def test_clean_line_strips_control_chars_and_redacts_before_cutting():
    from agents.common.redact import clean_line

    secret = "token=" + "a1b2c3d4" * 6
    line = "\x1b[31mERROR\x1b[0m\x00 " + "x" * 285 + " " + secret
    cleaned = clean_line(line, max_chars=300)
    assert "\x1b" not in cleaned and "\x00" not in cleaned and len(cleaned) <= 300
    assert "a1b2c3d4" not in cleaned, "자르기 전에 가려서, 잘린 비밀 조각도 남지 않는다"


def test_llm_logs_token_usage_events(tmp_path):
    events = []
    client, _ = fake_client(SimpleNamespace(content="hi", tool_calls=None), usage=(120, 30))
    guard = ConversationGuard(GuardConfig(stop_file=str(tmp_path / "S")), "ctx-1", environ={})
    llm = LLM(LLMConfig("u", "model-x", "k", 1000), guard, client, usage_log=events.append)
    asyncio.run(llm.chat([{"role": "user", "content": "x"}]))
    assert events == [{"event": "llm_usage", "context_id": "ctx-1", "model": "model-x", "prompt_tokens": 120, "completion_tokens": 30}]


def test_a2a_log_write_fills_in_the_time(tmp_path):
    log = A2ALog(tmp_path / "a.jsonl", "watcher")
    log.write({"event": "incident", "action": "opened"})
    entry = json.loads((tmp_path / "a.jsonl").read_text(encoding="utf-8"))
    assert entry["agent"] == "watcher" and entry["time"].startswith("20")
