import json
import random
import string

import pytest

from agents.common.guard import (
    Action,
    ConversationGuard,
    GuardConfig,
    Reason,
    human_approval,
    is_trivial,
    jsonl_logger,
    poll_config,
    similarity,
)


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def make(tmp_path, clock=None, events=None, environ=None, **overrides):
    config = GuardConfig(
        **{
            "min_interval_s": 0,
            "max_per_minute": None,
            "owner_check_every": None,
            "stop_file": str(tmp_path / "STOP"),
            **overrides,
        }
    )
    return ConversationGuard(
        config,
        conversation_id="t",
        clock=clock or FakeClock(),
        environ={} if environ is None else environ,
        log=events.append if events is not None else None,
    )


def send(guard, text):
    decision = guard.before_send(text)
    if decision.allowed:
        guard.after_send(text)
    return decision


def distinct(n):
    """서로 충분히 다른 문장을 만든다 (n이 다르면 유사도가 낮다)."""
    rng = random.Random(n)
    return " ".join("".join(rng.choices(string.ascii_lowercase, k=rng.randint(4, 9))) for _ in range(8))


# ---- 최대 턴 ----------------------------------------------------------------


def test_max_turns_stops_the_21st_message(tmp_path):
    guard = make(tmp_path)
    for n in range(20):
        assert send(guard, distinct(n)).allowed
    decision = guard.before_send(distinct(99))
    assert decision.action == Action.STOP and decision.reason == Reason.MAX_TURNS


def test_received_messages_count_as_turns(tmp_path):
    guard = make(tmp_path, max_turns=3)
    assert guard.on_receive(distinct(1)).allowed
    assert send(guard, distinct(2)).allowed
    assert guard.on_receive(distinct(3)).allowed
    assert guard.before_send(distinct(4)).reason == Reason.MAX_TURNS


# ---- [END] ----------------------------------------------------------------------


def test_received_end_signal_stops(tmp_path):
    events = []
    guard = make(tmp_path, events=events)
    decision = guard.on_receive("작업 끝났습니다 [END]")
    assert decision.action == Action.STOP and decision.reason == Reason.END_SIGNAL
    assert guard.before_send("hello again, new question").reason == Reason.ALREADY_ENDED
    assert events[0]["reason"] == "end_signal"


def test_sending_end_signal_closes_the_conversation(tmp_path):
    guard = make(tmp_path)
    assert send(guard, "최종 보고입니다 [END]").allowed
    assert guard.ended
    assert guard.before_send(distinct(1)).reason == Reason.ALREADY_ENDED


# ---- 인사, 확인 메시지 -----------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    ["안녕하세요", "감사합니다!", "확인했습니다.", "ok", "OK thanks", "네 알겠습니다", "got it", "👍", "Thank you!", "  ", "네~"],
)
def test_trivial_messages_are_ignored(tmp_path, text):
    guard = make(tmp_path)
    decision = guard.on_receive(text)
    assert decision.action == Action.IGNORE and decision.reason == Reason.TRIVIAL_MESSAGE
    assert guard.turns == 0, "무시한 메시지는 턴으로 세지 않는다"


@pytest.mark.parametrize(
    "text",
    [
        '{"type": "incident_report"}',
        "확인 필요: issued_count 가 total 을 넘었습니다",
        "ok but the database shows 848 rows for 100 coupons",
        "[END]",
    ],
)
def test_substantive_messages_are_not_trivial(text):
    assert not is_trivial(text) or text == "[END]"


# ---- 속도 제한 ----------------------------------------------------------------


def test_per_minute_limit_stops_the_7th_message(tmp_path):
    clock = FakeClock()
    guard = make(tmp_path, clock, max_per_minute=6, max_turns=None)
    for n in range(6):
        assert send(guard, distinct(n)).allowed
        clock.advance(1)
    decision = guard.before_send(distinct(50))
    assert decision.action == Action.STOP and decision.reason == Reason.RATE_LIMIT


def test_per_minute_window_slides(tmp_path):
    clock = FakeClock()
    guard = make(tmp_path, clock, max_per_minute=2, max_turns=None)
    assert send(guard, distinct(1)).allowed
    assert send(guard, distinct(2)).allowed
    clock.advance(61)
    assert send(guard, distinct(3)).allowed


def test_min_interval_asks_to_wait(tmp_path):
    clock = FakeClock()
    guard = make(tmp_path, clock, min_interval_s=5)
    assert send(guard, distinct(1)).allowed
    clock.advance(2)
    decision = guard.before_send(distinct(2))
    assert decision.action == Action.WAIT and decision.reason == Reason.MIN_INTERVAL
    assert decision.wait_s == pytest.approx(3)
    clock.advance(3)
    assert guard.before_send(distinct(2)).allowed


# ---- 유사도 -------------------------------------------------------------------


def test_similarity_helper():
    assert similarity("hello world", "hello  WORLD") == 1.0
    assert similarity("aaaa", "zzzz") == 0.0


def test_similar_message_stops(tmp_path):
    events = []
    guard = make(tmp_path, events=events)
    first = "원인 분석 결과를 정리해서 보내 드립니다. 발급 수가 총 수량을 넘었습니다."
    assert send(guard, first).allowed
    decision = guard.before_send(first + " 감사합니다")
    assert decision.action == Action.STOP and decision.reason == Reason.SIMILAR_MESSAGE
    assert events[-1]["reason"] == "similar_message"


def test_incoming_echo_is_detected(tmp_path):
    guard = make(tmp_path)
    text = "same request repeated again and again with identical content"
    assert guard.on_receive(text).allowed
    assert guard.on_receive(text).reason == Reason.SIMILAR_MESSAGE


def test_dissimilar_messages_pass(tmp_path):
    guard = make(tmp_path)
    assert send(guard, "alpha " * 10).allowed
    assert send(guard, "completely different topic about databases and indexes").allowed


def test_only_the_last_five_messages_are_compared(tmp_path):
    guard = make(tmp_path, max_turns=None)
    first = "the very first message that will fall out of the window soon"
    assert send(guard, first).allowed
    for n in range(5):
        assert send(guard, distinct(n)).allowed
    assert send(guard, first).allowed


# ---- 주인 확인 ----------------------------------------------------------------


def test_owner_check_every_five_turns(tmp_path):
    guard = make(tmp_path, owner_check_every=5, max_turns=None)
    for n in range(5):
        assert send(guard, distinct(n)).allowed
    assert guard.owner_check_pending
    decision = guard.before_send(distinct(10))
    assert decision.action == Action.OWNER_CHECK and decision.reason == Reason.OWNER_CHECK_REQUIRED
    assert guard.owner_decision(True).allowed
    assert send(guard, distinct(11)).allowed


def test_owner_declines_stops_the_conversation(tmp_path):
    events = []
    guard = make(tmp_path, events=events, owner_check_every=2, max_turns=None)
    send(guard, distinct(1))
    send(guard, distinct(2))
    decision = guard.owner_decision(False)
    assert decision.action == Action.STOP and decision.reason == Reason.OWNER_DECLINED
    assert guard.before_send(distinct(3)).reason == Reason.ALREADY_ENDED
    assert any(event["reason"] == "owner_declined" for event in events)


def test_owner_check_blocks_incoming_too(tmp_path):
    guard = make(tmp_path, owner_check_every=1, max_turns=None)
    assert guard.on_receive(distinct(1)).allowed
    assert guard.on_receive(distinct(2)).action == Action.OWNER_CHECK


# ---- 토큰 예산, 타임아웃 -------------------------------------------------------


def test_token_budget(tmp_path):
    guard = make(tmp_path, token_budget=1000)
    guard.add_tokens(600)
    assert guard.tokens_left == 400
    assert send(guard, distinct(1)).allowed
    guard.add_tokens(400)
    decision = guard.before_send(distinct(2))
    assert decision.action == Action.STOP and decision.reason == Reason.TOKEN_BUDGET


def test_task_timeout(tmp_path):
    clock = FakeClock()
    guard = make(tmp_path, clock, task_timeout_s=60)
    assert guard.seconds_left == 60
    clock.advance(61)
    assert guard.before_send(distinct(1)).reason == Reason.TIMEOUT
    assert guard.seconds_left == 0


# ---- 비상 정지 ----------------------------------------------------------------


def test_stop_file(tmp_path):
    events = []
    guard = make(tmp_path, events=events)
    assert send(guard, distinct(1)).allowed
    (tmp_path / "STOP").write_text("")
    for decision in (guard.before_send(distinct(2)), guard.on_receive(distinct(3))):
        assert decision.action == Action.STOP
    assert events[0]["reason"] == "emergency_stop"


@pytest.mark.parametrize("value", ["1", "true", "YES"])
def test_kill_switch_env(tmp_path, value):
    guard = make(tmp_path, environ={"KILL_SWITCH": value})
    assert guard.before_send(distinct(1)).reason == Reason.KILL_SWITCH


def test_kill_switch_off_values(tmp_path):
    guard = make(tmp_path, environ={"KILL_SWITCH": "0"})
    assert guard.before_send(distinct(1)).allowed


# ---- 로그 -----------------------------------------------------------------------


def test_every_stop_is_logged_with_a_reason(tmp_path):
    events = []
    guard = make(tmp_path, events=events, max_turns=1)
    send(guard, distinct(1))
    guard.before_send(distinct(2))
    assert events and all(event["reason"] and event["conversation_id"] == "t" for event in events)


def test_jsonl_logger_writes_lines(tmp_path):
    path = tmp_path / "logs" / "guard.jsonl"
    guard = ConversationGuard(
        GuardConfig(max_turns=1, min_interval_s=0, max_per_minute=None, owner_check_every=None, stop_file=str(tmp_path / "S")),
        conversation_id="c1",
        environ={},
        log=jsonl_logger(path),
    )
    send(guard, distinct(1))
    guard.before_send(distinct(2))
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert lines[0]["reason"] == "max_turns" and lines[0]["event"] == "guard"


# ---- 폴링 설정 ----------------------------------------------------------------


def test_poll_config_only_applies_rate_and_emergency(tmp_path):
    base = GuardConfig(stop_file=str(tmp_path / "STOP"), min_interval_s=0, max_per_minute=6)
    clock = FakeClock()
    guard = ConversationGuard(poll_config(base), "poll", clock=clock, environ={})
    for _ in range(6):
        assert send(guard, "poll")
        clock.advance(1)
    # 같은 내용을 반복해도 유사도로 끊기지 않고, 턴 제한도 없다. 속도 제한만 걸린다.
    assert guard.before_send("poll").reason == Reason.RATE_LIMIT


def test_poll_guard_ignores_similarity_and_turns(tmp_path):
    base = GuardConfig(stop_file=str(tmp_path / "STOP"), min_interval_s=0, max_per_minute=None)
    clock = FakeClock()
    guard = ConversationGuard(poll_config(base), "poll", clock=clock, environ={})
    for _ in range(50):
        assert send(guard, "poll").allowed
        clock.advance(1)


def test_from_env_reads_overrides():
    config = GuardConfig.from_env({"GUARD_MAX_TURNS": "7", "GUARD_SIMILARITY": "0.9", "GUARD_STOP_FILE": "X"})
    assert (config.max_turns, config.similarity_threshold, config.stop_file) == (7, 0.9, "X")
    assert GuardConfig.from_env({}).max_turns == 20


# ---- 사람 승인 -----------------------------------------------------------------


@pytest.mark.parametrize("answer,expected", [("y", True), ("YES", True), ("", False), ("n", False), ("yep", False)])
def test_human_approval(answer, expected):
    events = []
    assert human_approval("push?", ask=lambda _: answer, log=events.append) is expected
    assert events[0]["approved"] is expected


def test_human_approval_denies_on_eof():
    def raise_eof(_):
        raise EOFError

    assert human_approval("push?", ask=raise_eof) is False


# ---- 보강: 폴링은 영구 정지되지 않는다, [END]는 주인 확인 중에도 받는다 ------------------------


def test_poll_guard_recovers_after_a_rate_stop(tmp_path):
    base = GuardConfig(stop_file=str(tmp_path / "STOP"), min_interval_s=0, max_per_minute=2)
    clock = FakeClock()
    guard = ConversationGuard(poll_config(base), "poll", clock=clock, environ={})
    assert send(guard, "poll").allowed and send(guard, "poll").allowed
    assert guard.before_send("poll").reason == Reason.RATE_LIMIT
    clock.advance(61)
    assert guard.before_send("poll").allowed, "창이 지나면 다시 받아들인다"


def test_regular_conversation_stays_stopped_after_a_rate_stop(tmp_path):
    clock = FakeClock()
    guard = make(tmp_path, clock, max_per_minute=1, max_turns=None)
    assert send(guard, distinct(1)).allowed
    assert guard.before_send(distinct(2)).reason == Reason.RATE_LIMIT
    clock.advance(120)
    assert guard.before_send(distinct(3)).reason == Reason.ALREADY_ENDED


def test_end_signal_is_accepted_while_owner_check_is_pending(tmp_path):
    guard = make(tmp_path, owner_check_every=1, max_turns=None)
    assert guard.on_receive(distinct(1)).allowed
    assert guard.owner_check_pending
    decision = guard.on_receive("정리 끝났습니다 [END]")
    assert decision.action == Action.STOP and decision.reason == Reason.END_SIGNAL


# ---- 보강: JSON 메시지의 봉투는 유사도에서 뺀다 -----------------------------------------------------------------


def question(text, incident="inc-20261215-070000-1#1"):
    return json.dumps({"type": "question", "incident_id": incident, "question": text}, ensure_ascii=False)


def test_different_questions_are_not_mistaken_for_a_loop(tmp_path):
    guard = make(tmp_path, max_turns=None)
    assert send(guard, question("5xx 응답이 어떤 경로에서 났나요?")).allowed
    assert send(guard, question("느린 요청은 몇 건인가요?")).allowed
    assert send(guard, question("데이터베이스에서 오류가 있었나요?")).allowed


def test_the_same_question_is_still_caught_even_if_the_envelope_changes(tmp_path):
    guard = make(tmp_path, max_turns=None)
    assert send(guard, question("5xx 응답이 어떤 경로에서 났나요?", incident="inc-1#1")).allowed
    decision = guard.before_send(question("5xx 응답이 어떤 경로에서 났나요?", incident="inc-1#2"))
    assert decision.action == Action.STOP and decision.reason == Reason.SIMILAR_MESSAGE


def test_comparable_text_ignores_the_envelope_but_never_becomes_empty():
    from agents.common.guard import comparable

    assert comparable(question("hello there")) == "hello there"
    assert comparable('{"type": "verify_request", "incident_id": "x"}') == '{"type": "verify_request", "incident_id": "x"}'
    assert comparable("plain text") == "plain text" and comparable("[1, 2]") == "[1, 2]"
    assert similarity(question("aaaa bbbb cccc"), question("zzzz yyyy xxxx")) < 0.3


def answer(text, question_text, lines):
    return json.dumps({"type": "answer", "incident_id": "inc-1#1", "question": question_text, "answer": text,
                       "evidence": [{"source": "get_app_logs", "lines": lines}], "untrusted_evidence": True,
                       "answered_by": "watcher"}, ensure_ascii=False)


def test_answers_with_the_same_evidence_but_different_words_are_not_a_loop(tmp_path):
    guard = make(tmp_path, max_turns=None)
    lines = [f"07:52:{n:02d} INFO POST /api/events/1/issue status=500 3830ms error=OperationalError" for n in range(15)]
    assert send(guard, answer("최근 10분 동안 5xx가 17건입니다.", "5xx는 몇 건인가요?", lines)).allowed
    assert send(guard, answer("느린 요청은 927건이고 대부분 3초 안팎입니다.", "느린 요청은 몇 건인가요?", lines)).allowed


def test_the_same_answer_to_the_same_question_is_still_a_loop(tmp_path):
    guard = make(tmp_path, max_turns=None)
    assert send(guard, answer("5xx가 17건입니다.", "5xx는 몇 건인가요?", ["a"])).allowed
    assert guard.before_send(answer("5xx가 17건입니다.", "5xx는 몇 건인가요?", ["b"])).reason == Reason.SIMILAR_MESSAGE


def test_a_short_answer_is_not_compared_with_the_question_it_repeats(tmp_path):
    guard = make(tmp_path, max_turns=None)
    long_question = "서로 다른 질문 번호 0: " + "a" * 40
    assert guard.on_receive(question(long_question)).allowed
    assert send(guard, answer("사실입니다.", long_question, ["x"])).allowed


def test_the_same_answer_text_to_different_questions_is_not_a_loop(tmp_path):
    guard = make(tmp_path, max_turns=None)
    assert send(guard, answer("해당하는 로그가 없습니다.", "5xx는 몇 건인가요?", ["a"])).allowed
    assert send(guard, answer("해당하는 로그가 없습니다.", "데이터베이스 오류가 있었나요? 연결 문제는요?", ["b"])).allowed
    assert send(guard, answer("해당하는 로그가 없습니다.", "재시작한 컨테이너가 있나요? 있다면 어느 것인가요?", ["c"])).allowed


def test_different_message_types_are_not_compared_with_each_other(tmp_path):
    guard = make(tmp_path, max_turns=None)
    text = "같은 문장이 들어 있는 메시지입니다 " * 3
    assert guard.on_receive(json.dumps({"type": "question", "question": text})).allowed
    assert send(guard, json.dumps({"type": "answer", "question": "다른 질문", "answer": text})).allowed
