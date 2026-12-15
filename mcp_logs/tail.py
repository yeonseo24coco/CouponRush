"""로그 파일을 끝에서부터 읽어 최근 N분만 가져온다."""

import json
import os
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path

from mcp_logs.sanitize import MAX_SCAN_BYTES

CHUNK = 64 * 1024
ORDER_SLACK = timedelta(seconds=5)  # worker 여러 개가 한 파일에 쓰면 줄 순서가 조금 어긋날 수 있다


def lines_from_end(path: Path) -> Iterator[bytes]:
    with open(path, "rb") as file:
        position = file.seek(0, os.SEEK_END)
        partial = b""
        while position > 0:
            size = min(CHUNK, position)
            position -= size
            file.seek(position)
            lines = (file.read(size) + partial).split(b"\n")
            partial = lines.pop(0)
            yield from reversed(lines)
        yield partial


def recent_entries(
    path: Path, since: datetime, timestamp_of: Callable[[dict], datetime | None]
) -> tuple[list[dict], bool]:
    """since 이후의 JSON 줄을 최신순으로 돌려준다. 두 번째 값은 스캔 상한에 걸려 일부를 못 봤는지."""
    entries: list[dict] = []
    scanned = 0
    try:
        for raw in lines_from_end(path):
            scanned += len(raw) + 1
            if scanned > MAX_SCAN_BYTES:
                return entries, True
            try:
                entry = json.loads(raw)
                when = timestamp_of(entry)
            except (ValueError, TypeError):
                continue  # 빈 줄, 쓰는 중인 줄, JSON이 아닌 줄
            if when is None:
                continue
            if when < since - ORDER_SLACK:
                break
            if when >= since:
                entries.append(entry)
    except FileNotFoundError:
        raise
    return entries, False


def app_time(entry: dict) -> datetime | None:
    try:
        return datetime.fromisoformat(entry["time"]).astimezone(timezone.utc)
    except (KeyError, ValueError, TypeError):
        return None


def pg_time(entry: dict) -> datetime | None:
    """PostgreSQL jsonlog의 timestamp: '2026-12-15 07:00:00.123 UTC' (로그 시간대가 UTC일 때)."""
    stamp = entry.get("timestamp")
    if not isinstance(stamp, str) or len(stamp) < 19:
        return None
    try:
        return datetime.strptime(stamp[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
