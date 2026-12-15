"""모든 A2A 메시지를 JSON 한 줄씩 logs/a2a.jsonl에 기록한다. 비밀 값은 가린다."""

import json
import threading
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path

from agents.common.redact import redact  # noqa: F401  (다른 모듈이 여기서 가져다 쓴다)


MAX_BYTES = 5 * 1024 * 1024  # 이 크기를 넘으면 a2a.jsonl.1 ... 로 밀어낸다
BACKUPS = 3


class A2ALog:
    def __init__(self, path: str | Path, agent: str, secrets: Iterable[str] = (), max_bytes: int = MAX_BYTES, backups: int = BACKUPS):
        self.path = Path(path)
        self.max_bytes, self.backups = max_bytes, backups
        self.agent = agent
        self.secrets = tuple(secrets)
        self._lock = threading.Lock()

    def record(
        self,
        direction: str,
        text: str,
        *,
        context_id: str | None = None,
        task_id: str | None = None,
        message_id: str | None = None,
        peer: str | None = None,
        kind: str = "message",
        state: str | None = None,
    ) -> dict:
        """direction은 'out'(보냄) 또는 'in'(받음)."""
        entry = {
            "time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "agent": self.agent,
            "direction": direction,
            "peer": peer,
            "kind": kind,
            "context_id": context_id,
            "task_id": task_id,
            "message_id": message_id,
            "state": state,
            "text": redact(text, self.secrets),
        }
        self.write(entry)
        return entry

    def write(self, entry: dict) -> None:
        """guard 이벤트처럼 미리 만든 항목을 그대로 덧붙인다."""
        entry = {"agent": self.agent, **entry}
        entry.setdefault("time", datetime.now(timezone.utc).isoformat(timespec="milliseconds"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            self._rotate_if_needed()
            with self.path.open("a", encoding="utf-8") as file:
                file.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def _rotate_if_needed(self) -> None:
        """한 프로세스가 한 파일을 쓰므로 lock 안에서 이름만 바꾸면 안전하다."""
        try:
            if self.max_bytes <= 0 or self.path.stat().st_size < self.max_bytes:
                return
        except FileNotFoundError:
            return
        for index in range(self.backups, 0, -1):
            source = self.path if index == 1 else self.path.with_name(f"{self.path.name}.{index - 1}")
            if source.exists():
                source.replace(self.path.with_name(f"{self.path.name}.{index}"))

    def guard_logger(self):
        """ConversationGuard의 log 콜백으로 쓴다. 중단 이유가 같은 파일에 남는다."""

        def write(event: dict) -> None:
            event = dict(event)
            wall = event.get("time")
            event["time"] = (
                datetime.fromtimestamp(wall, timezone.utc).isoformat(timespec="milliseconds")
                if isinstance(wall, (int, float))
                else datetime.now(timezone.utc).isoformat(timespec="milliseconds")
            )
            event["context_id"] = event.get("conversation_id")
            self.write(event)

        return write
