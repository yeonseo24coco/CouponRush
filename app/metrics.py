"""모니터링용 지표."""

import json
import os
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone

from app.config import settings

WINDOW = timedelta(seconds=60)
# worker 여러 개가 한 파일에 쓰므로 줄 순서가 시간순과 조금 어긋날 수 있다.
ORDER_SLACK = timedelta(seconds=5)
CHUNK_SIZE = 64 * 1024


def _lines_from_end(path: str) -> Iterator[bytes]:
    with open(path, "rb") as file:
        position = file.seek(0, os.SEEK_END)
        partial = b""
        while position > 0:
            size = min(CHUNK_SIZE, position)
            position -= size
            file.seek(position)
            lines = (file.read(size) + partial).split(b"\n")
            partial = lines.pop(0)
            yield from reversed(lines)
        yield partial


def avg_issue_response_ms(event_id: int) -> float:
    """최근 1분 발급 API 평균 응답 시간(ms). 모든 worker가 함께 쓰는 로그 파일로 계산한다.

    해당 시간에 요청이 없으면 0을 돌려준다.
    """
    issue_path = f"/api/events/{event_id}/issue"
    cutoff = datetime.now(timezone.utc) - WINDOW
    total, count = 0.0, 0

    for line in _lines_from_end(settings.log_file):
        try:
            entry = json.loads(line)
            logged_at = datetime.fromisoformat(entry["time"])
        except (ValueError, KeyError, TypeError):
            continue  # 빈 줄, 쓰는 중인 줄
        if logged_at < cutoff - ORDER_SLACK:
            break
        if (
            logged_at >= cutoff
            and entry.get("method") == "POST"
            and entry.get("path") == issue_path
        ):
            total += entry["duration_ms"]
            count += 1

    return round(total / count, 2) if count else 0.0
