"""장애 상태 추적. LLM 없이 Zabbix Problem 목록의 변화만 본다."""

import itertools
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone


def _fingerprint(problems: list[dict]) -> str:
    return "|".join(sorted(f"{p.get('severity')}:{p.get('name')}" for p in problems))


@dataclass
class Incident:
    id: str
    problems: list[dict]
    fingerprint: str
    detected_at: str
    revision: int = 1
    changed_at: float = 0.0  # Problem 목록이 마지막으로 바뀐 시각 (clock 기준)
    report: dict | None = None
    report_failed_at: float | None = None
    status: str = "open"  # open | resolved
    resolved_at: str | None = None

    @property
    def key(self) -> str:
        return f"{self.id}#{self.revision}"


@dataclass
class IncidentTracker:
    """Problem이 안정될 때까지(settle_s) 기다렸다가 보고 대상으로 삼는다.

    Problem이 하나씩 차례로 뜨는 동안 보고서를 여러 번 쓰지 않기 위해서다.
    """

    settle_s: float = 45.0
    clock: Callable[[], float] = None
    _ids: itertools.count = field(default_factory=lambda: itertools.count(1))
    current: Incident | None = None
    history: list[Incident] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.clock is None:
            import time

            self.clock = time.monotonic

    def update(self, problems: list[dict]) -> str | None:
        """Problem 목록을 반영하고 일어난 일을 돌려준다: opened / changed / resolved / None."""
        now = self.clock()
        if not problems:
            if self.current:
                self.current.status = "resolved"
                self.current.resolved_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                self.history.append(self.current)
                self.current = None
                return "resolved"
            return None

        fingerprint = _fingerprint(problems)
        if self.current is None:
            stamp = datetime.now(timezone.utc)
            self.current = Incident(
                id=f"inc-{stamp:%Y%m%d-%H%M%S}-{next(self._ids)}",
                problems=problems,
                fingerprint=fingerprint,
                detected_at=stamp.isoformat(timespec="seconds"),
                changed_at=now,
            )
            return "opened"
        if fingerprint != self.current.fingerprint:
            self.current.problems = problems
            self.current.fingerprint = fingerprint
            self.current.revision += 1
            self.current.changed_at = now
            self.current.report = None
            self.current.report_failed_at = None
            return "changed"
        return None

    def needs_report(self, retry_after_s: float = 60.0) -> Incident | None:
        """안정됐는데 아직 보고서가 없는 장애. 실패했으면 retry_after_s 뒤에 다시 시도한다."""
        incident = self.current
        if incident is None or incident.report is not None:
            return None
        now = self.clock()
        if now - incident.changed_at < self.settle_s:
            return None
        if incident.report_failed_at is not None and now - incident.report_failed_at < retry_after_s:
            return None
        return incident

    def undelivered(self, seen: list[str]) -> Incident | None:
        """보고서가 준비됐고 상대가 아직 못 본 장애."""
        incident = self.current
        if incident and incident.report is not None and incident.key not in seen:
            return incident
        return None
