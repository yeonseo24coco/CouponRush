"""PostgreSQL jsonlog 조회. 연결 문제, 느린 쿼리, 제약 위반, 그 밖의 오류로 나눈다."""

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from mcp_logs.sanitize import MAX_LIMIT, MAX_MINUTES, clamp, pack
from mcp_logs.tail import pg_time, recent_entries

CONNECTION_STATES = {"53300", "28P01", "28000", "57P03", "57P01", "57P02", "08000", "08001", "08003", "08004", "08006"}
CONNECTION_WORDS = re.compile(
    r"(?i)too many (connections|clients)|connection refused|could not connect|password authentication failed|"
    r"no pg_hba\.conf entry|remaining connection slots|terminating connection|system is (starting up|shutting down)"
)
DURATION = re.compile(r"duration: ([0-9.]+) ms")
CATEGORIES = ("connection", "slow_query", "constraint", "other_error")
SEVERITY_ERRORS = {"ERROR", "FATAL", "PANIC"}


def classify(entry: dict) -> str | None:
    """분류에 해당하지 않는 평범한 LOG 줄(체크포인트 등)은 None."""
    message = str(entry.get("message", ""))
    state = str(entry.get("state_code", ""))
    severity = str(entry.get("error_severity", ""))
    if state.startswith("23") or "violates" in message and "constraint" in message or "duplicate key" in message:
        return "constraint"
    if state in CONNECTION_STATES or CONNECTION_WORDS.search(message):
        return "connection"
    if message.startswith("duration:") and DURATION.search(message):
        return "slow_query"
    if severity in SEVERITY_ERRORS:
        return "other_error"
    return None


def describe(entry: dict, category: str) -> str:
    when = pg_time(entry)
    stamp = when.strftime("%H:%M:%S") if when else "?"
    parts = [stamp, f"[{entry.get('error_severity', '?')}]", f"[{category}]", str(entry.get("message", ""))]
    if entry.get("detail"):
        parts.append(f"| detail: {entry['detail']}")
    if entry.get("statement") and category != "slow_query":
        parts.append(f"| statement: {str(entry['statement'])[:120]}")
    return " ".join(parts)


def log_files(directory: Path) -> list[Path]:
    """최근에 쓴 JSON 로그 파일 순서 (요일별 파일이라 이름이 아니라 수정 시각으로 고른다)."""
    files = [p for p in Path(directory).glob("*.json") if p.is_file()]
    return sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)[:2]


def get_postgres_logs(directory: Path, minutes: int = 10, limit: int = 50, now: datetime | None = None) -> dict:
    minutes = clamp(minutes, 1, MAX_MINUTES, 10)
    limit = clamp(limit, 1, MAX_LIMIT, 50)
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(minutes=minutes)

    files = log_files(directory)
    if not files:
        raise ValueError("no PostgreSQL JSON log file found yet")

    entries, scan_limited = [], False
    for path in files:
        found, limited = recent_entries(path, since, pg_time)
        entries.extend(found)
        scan_limited = scan_limited or limited
    entries.sort(key=lambda e: e.get("timestamp", ""), reverse=True)

    counts = dict.fromkeys(CATEGORIES, 0)
    slowest = None
    selected: list[tuple[dict, str]] = []
    for entry in entries:
        category = classify(entry)
        if category is None:
            continue
        counts[category] += 1
        selected.append((entry, category))
        if category == "slow_query":
            match = DURATION.search(str(entry.get("message", "")))
            slowest = max(slowest or 0.0, float(match.group(1))) if match else slowest

    # 같은 내용이 반복되면 한 줄로 묶고 횟수를 붙인다 (최신 줄이 대표). 건수 요약은 원래 줄 수를 그대로 센다.
    grouped: dict[tuple, list] = {}
    for entry, category in selected:
        key = (category, entry.get("error_severity"), entry.get("message"))
        if key in grouped:
            grouped[key][1] += 1
        else:
            grouped[key] = [describe(entry, category), 1]
    lines = [text + (f" (x{count})" if count > 1 else "") for text, count in grouped.values()]

    return pack(
        "postgres json log",
        lines[:limit],
        summary={"window_minutes": minutes, "total_lines": len(entries), "counts": counts, "slowest_query_ms": slowest},
        matched=len(selected),
        distinct=len(grouped),
        more_available=len(grouped) > limit or scan_limited,
        scan_limited=scan_limited,
    )


def recent_lines(directory: Path, lines: int) -> list[str]:
    """컨테이너 로그 대용: 분류와 상관없이 가장 최근 줄."""
    since = datetime.now(timezone.utc) - timedelta(minutes=MAX_MINUTES)
    files = log_files(directory)
    if not files:
        raise ValueError("no PostgreSQL JSON log file found yet")
    entries, _ = recent_entries(files[0], since, pg_time)
    out = []
    for entry in entries[:lines]:
        out.append(describe(entry, classify(entry) or "log"))
    return out
