"""대화 폭주 방지 guard. Watcher와 Fixer가 함께 쓴다.

한 번의 대화(conversation)마다 `ConversationGuard` 하나를 만든다.
메시지를 보내기 전에 `before_send`, 받았을 때 `on_receive`를 부르고, 실제로 보낸 뒤에는
`after_send`를 부른다. 돌려받은 `Decision.action`에 따라 호출하는 쪽이 행동한다.

"턴"은 이 대화에서 오간 메시지 하나(보냄 또는 받음)를 뜻한다.

중단하거나 무시할 때마다 이유(reason)를 로그 콜백으로 남긴다.
"""

import difflib
import json
import os
import re
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

END_SIGNAL = "[END]"


class Action(str, Enum):
    ALLOW = "allow"  # 진행
    WAIT = "wait"  # wait_s초 기다렸다가 다시 시도
    IGNORE = "ignore"  # 이 메시지는 처리하지 않는다 (대화는 계속)
    OWNER_CHECK = "owner_check"  # 주인 확인이 끝날 때까지 멈춤
    STOP = "stop"  # 대화를 끝낸다


class Reason(str, Enum):
    EMERGENCY_STOP = "emergency_stop"  # STOP 파일
    KILL_SWITCH = "kill_switch"  # 환경변수
    ALREADY_ENDED = "already_ended"
    TIMEOUT = "timeout"
    TOKEN_BUDGET = "token_budget"
    MAX_TURNS = "max_turns"
    END_SIGNAL = "end_signal"
    TRIVIAL_MESSAGE = "trivial_message"
    SIMILAR_MESSAGE = "similar_message"
    RATE_LIMIT = "rate_limit"
    MIN_INTERVAL = "min_interval"
    OWNER_CHECK_REQUIRED = "owner_check_required"
    OWNER_DECLINED = "owner_declined"


@dataclass(frozen=True)
class Decision:
    action: Action
    reason: Reason | None = None
    detail: str = ""
    wait_s: float = 0.0

    @property
    def allowed(self) -> bool:
        return self.action == Action.ALLOW


ALLOW = Decision(Action.ALLOW)


@dataclass(frozen=True)
class GuardConfig:
    """None으로 두면 그 규칙은 끈다 (폴링처럼 짧은 반복 호출용)."""

    max_turns: int | None = 20
    max_per_minute: int | None = 6
    min_interval_s: float = 5.0
    similarity_threshold: float | None = 0.85
    similarity_window: int = 5
    owner_check_every: int | None = 5
    token_budget: int | None = 300_000
    task_timeout_s: float | None = 900.0
    stop_file: str = "STOP"
    latching: bool = True  # False면 중단해도 다음 호출은 다시 검사한다 (폴링용)

    @classmethod
    def from_env(cls, env: Mapping[str, str], **overrides) -> "GuardConfig":
        def number(name, default, cast):
            value = env.get(name)
            return cast(value) if value not in (None, "") else default

        values = dict(
            max_turns=number("GUARD_MAX_TURNS", 20, int),
            max_per_minute=number("GUARD_MAX_PER_MINUTE", 6, int),
            min_interval_s=number("GUARD_MIN_INTERVAL_S", 5.0, float),
            similarity_threshold=number("GUARD_SIMILARITY", 0.85, float),
            owner_check_every=number("GUARD_OWNER_CHECK_EVERY", 5, int),
            task_timeout_s=number("GUARD_TASK_TIMEOUT_S", 900.0, float),
            stop_file=env.get("GUARD_STOP_FILE") or "STOP",
        )
        values.update(overrides)
        return cls(**values)


def poll_config(base: GuardConfig) -> GuardConfig:
    """폴링용: 속도 제한과 비상 정지만 적용한다."""
    return GuardConfig(
        max_turns=None,
        max_per_minute=base.max_per_minute,
        min_interval_s=base.min_interval_s,
        similarity_threshold=None,
        owner_check_every=None,
        token_budget=None,
        task_timeout_s=None,
        stop_file=base.stop_file,
        latching=False,
    )


_TRIVIAL_WORDS = (
    "안녕하세요|안녕|반갑습니다|감사합니다|감사해요|감사|고마워요|고마워|고맙습니다|확인했습니다|확인했어요|확인했어|확인|"
    "알겠습니다|알겠어요|알겠어|알았어요|알았어|넵|네네|네|예|응|좋아요|좋습니다|수고하세요|수고|"
    "hello|hi|hey|thanks|thank you|thx|ok|okay|got it|roger|ack|acknowledged|noted|sure|yes|yep|cool|great|bye"
)
_TRIVIAL = re.compile(rf"^(?:(?:{_TRIVIAL_WORDS})\s*)+$", re.IGNORECASE)


def is_trivial(text: str) -> bool:
    """인사나 단순 확인 메시지인지. 구조화된 JSON 메시지는 절대 아니다."""
    stripped = text.strip()
    if not stripped:
        return True
    if stripped[0] in "{[" or len(stripped) > 40:
        return False
    cleaned = re.sub(r"[.,!?~…:;👍🙏]+", " ", stripped).strip()
    if not cleaned:  # 문장부호나 이모지만 있음
        return True
    return bool(_TRIVIAL.match(cleaned))


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower())


# 유사도를 잴 때 빼는 값: 메시지의 봉투(내용이 달라도 거의 같다)와 첨부 자료(근거 로그 원문).
# 근거는 질문이 달라도 같을 수 있어서, 그것만으로 "같은 말의 반복"이라고 볼 수 없다.
ENVELOPE_KEYS = frozenset({"type", "incident_id", "evidence", "untrusted_evidence", "answered_by"})


def comparable(text: str) -> str:
    """유사도를 잴 글. JSON 메시지는 봉투와 첨부 근거를 빼고 내용 값만 이어 붙인다.

    질문 두 개가 `{"type": "question", "incident_id": ..., "question": ...}`로 대부분 같아 보이거나,
    답 두 개의 근거 로그가 같다고 해서 내용이 다른데도 반복으로 오해받는 것을 막는다.
    내용이 하나도 없으면 원문 그대로 쓴다.
    """
    try:
        value = json.loads(text)
    except (ValueError, TypeError):
        return text
    if not isinstance(value, dict):
        return text
    parts = [
        v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, sort_keys=True)
        for k, v in value.items()
        if k not in ENVELOPE_KEYS
    ]
    return "\n".join(parts) if parts else text


def message_type(text: str) -> str | None:
    """프로토콜 JSON 메시지의 type. JSON이 아니면 None."""
    try:
        value = json.loads(text)
    except (ValueError, TypeError):
        return None
    return value.get("type") if isinstance(value, dict) and isinstance(value.get("type"), str) else None


def similarity(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, _normalize(comparable(a)), _normalize(comparable(b))).ratio()


LogFn = Callable[[dict], None]


def jsonl_logger(path: str | Path) -> LogFn:
    """guard 이벤트를 JSON 한 줄로 파일에 덧붙이는 로그 콜백."""
    path = Path(path)

    def write(event: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as file:
            file.write(json.dumps(event, ensure_ascii=False) + "\n")

    return write


@dataclass
class ConversationGuard:
    config: GuardConfig
    conversation_id: str = "default"
    clock: Callable[[], float] = time.monotonic
    wall_clock: Callable[[], float] = time.time
    environ: Mapping[str, str] = field(default_factory=lambda: os.environ)
    log: LogFn | None = None

    def __post_init__(self) -> None:
        self.turns = 0
        self.tokens_used = 0
        self.ended = False
        self.last_stop_reason: str | None = None
        self._recent: deque[str] = deque(maxlen=self.config.similarity_window)
        self._sent_at: deque[float] = deque()
        self._started_at = self.clock()
        self._owner_pending = False
        self._owner_checked_turn = 0

    # ---- 기록 ---------------------------------------------------------

    def _emit(self, decision: Decision, where: str) -> Decision:
        if decision.action == Action.STOP and decision.reason:
            self.last_stop_reason = decision.reason.value
        if decision.action != Action.ALLOW and self.log:
            self.log(
                {
                    "time": self.wall_clock(),
                    "event": "guard",
                    "conversation_id": self.conversation_id,
                    "where": where,
                    "action": decision.action.value,
                    "reason": decision.reason.value if decision.reason else None,
                    "detail": decision.detail,
                    "turns": self.turns,
                    "tokens_used": self.tokens_used,
                }
            )
        return decision

    def _stop(self, reason: Reason, detail: str, where: str) -> Decision:
        if self.config.latching:
            self.ended = True
        return self._emit(Decision(Action.STOP, reason, detail), where)

    # ---- 공통 검사 ------------------------------------------------------

    def _common_checks(self, where: str, skip_owner: bool = False) -> Decision | None:
        if Path(self.config.stop_file).exists():
            return self._stop(Reason.EMERGENCY_STOP, f"STOP file exists: {self.config.stop_file}", where)
        if str(self.environ.get("KILL_SWITCH", "")).strip().lower() in ("1", "true", "yes", "on"):
            return self._stop(Reason.KILL_SWITCH, "KILL_SWITCH is set", where)
        if self.ended:
            return self._emit(Decision(Action.STOP, Reason.ALREADY_ENDED, "conversation already ended"), where)
        timeout = self.config.task_timeout_s
        if timeout is not None and self.clock() - self._started_at > timeout:
            return self._stop(Reason.TIMEOUT, f"task exceeded {timeout:g}s", where)
        budget = self.config.token_budget
        if budget is not None and self.tokens_used >= budget:
            return self._stop(Reason.TOKEN_BUDGET, f"tokens used {self.tokens_used} >= budget {budget}", where)
        if self._owner_pending and not skip_owner:
            return self._emit(
                Decision(Action.OWNER_CHECK, Reason.OWNER_CHECK_REQUIRED, f"owner approval needed at turn {self.turns}"),
                where,
            )
        return None

    def _check_max_turns(self, where: str) -> Decision | None:
        limit = self.config.max_turns
        if limit is not None and self.turns >= limit:
            return self._stop(Reason.MAX_TURNS, f"reached {limit} turns", where)
        return None

    def _check_similar(self, text: str, where: str) -> Decision | None:
        threshold = self.config.similarity_threshold
        if threshold is None:
            return None
        kind = message_type(text)
        for previous in self._recent:
            # 프로토콜 메시지는 같은 종류끼리만 비교한다. 질문과 그 답, 서로 다른 단계의 메시지가
            # 닮아 보인다고 반복으로 볼 수는 없다. 반복은 같은 종류의 메시지가 되풀이되는 것이다.
            if kind is not None and message_type(previous) != kind:
                continue
            score = similarity(text, previous)
            if score >= threshold:
                return self._stop(
                    Reason.SIMILAR_MESSAGE,
                    f"similarity {score:.2f} >= {threshold} with one of the last {self.config.similarity_window} messages",
                    where,
                )
        return None

    def before_llm_call(self) -> Decision:
        """LLM을 부르기 전 검사: 비상 정지, 타임아웃, 토큰 예산, 주인 확인 대기."""
        return self._common_checks("llm") or ALLOW

    # ---- 보내기 전 / 후 --------------------------------------------------

    def before_send(self, text: str) -> Decision:
        blocked = self._common_checks("send") or self._check_max_turns("send") or self._check_similar(text, "send")
        if blocked:
            return blocked

        now = self.clock()
        limit = self.config.max_per_minute
        while self._sent_at and now - self._sent_at[0] >= 60:
            self._sent_at.popleft()
        if limit is not None and len(self._sent_at) >= limit:
            return self._stop(Reason.RATE_LIMIT, f"more than {limit} messages in 60s", "send")

        if self._sent_at:
            wait = self.config.min_interval_s - (now - self._sent_at[-1])
            if wait > 0:
                return self._emit(
                    Decision(Action.WAIT, Reason.MIN_INTERVAL, f"min interval {self.config.min_interval_s:g}s", wait),
                    "send",
                )
        return ALLOW

    def after_send(self, text: str) -> None:
        self._sent_at.append(self.clock())
        self._record(text)
        if END_SIGNAL in text:
            self.ended = True
            self._emit(Decision(Action.STOP, Reason.END_SIGNAL, "sent [END]"), "send")

    # ---- 받았을 때 -------------------------------------------------------

    def on_receive(self, text: str) -> Decision:
        # 주인 확인을 기다리는 중이어도 상대가 보낸 [END]는 받아들인다.
        blocked = self._common_checks("receive", skip_owner=END_SIGNAL in text)
        if blocked:
            return blocked
        if END_SIGNAL in text:
            self._record(text)
            self.ended = True
            return self._emit(Decision(Action.STOP, Reason.END_SIGNAL, "received [END]"), "receive")
        if is_trivial(text):
            return self._emit(Decision(Action.IGNORE, Reason.TRIVIAL_MESSAGE, "greeting or acknowledgement"), "receive")
        blocked = self._check_max_turns("receive") or self._check_similar(text, "receive")
        if blocked:
            return blocked
        self._record(text)
        return ALLOW

    def _record(self, text: str) -> None:
        self.turns += 1
        self._recent.append(text)
        every = self.config.owner_check_every
        if every and self.turns % every == 0 and self.turns > self._owner_checked_turn:
            self._owner_pending = True

    # ---- 주인 확인, 토큰 ------------------------------------------------

    @property
    def owner_check_pending(self) -> bool:
        return self._owner_pending

    def owner_decision(self, approved: bool) -> Decision:
        """주인이 계속하라고 하면 True, 아니면 False."""
        self._owner_pending = False
        self._owner_checked_turn = self.turns
        if approved:
            return ALLOW
        return self._stop(Reason.OWNER_DECLINED, f"owner declined at turn {self.turns}", "owner")

    def add_tokens(self, count: int) -> None:
        self.tokens_used += max(0, int(count))

    @property
    def tokens_left(self) -> int | None:
        budget = self.config.token_budget
        return None if budget is None else max(0, budget - self.tokens_used)

    @property
    def seconds_left(self) -> float | None:
        timeout = self.config.task_timeout_s
        return None if timeout is None else max(0.0, timeout - (self.clock() - self._started_at))


def human_approval(question: str, *, ask: Callable[[str], str] = input, log: LogFn | None = None) -> bool:
    """사람이 y 또는 yes라고 답해야만 True. 그 외(빈 입력, EOF 포함)는 모두 거절."""
    try:
        answer = ask(f"{question} [y/N] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        answer = ""
    approved = answer in ("y", "yes")
    if log:
        log({"time": time.time(), "event": "human_approval", "question": question, "approved": approved})
    return approved
