"""앱 JSON 로그(logs/app.log) 조회."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

from mcp_logs.sanitize import MAX_LIMIT, MAX_MINUTES, clamp, pack
from mcp_logs.tail import app_time, recent_entries

LEVELS = ("all", "info", "warn", "error")
SLOW_MS = 2000.0
SLOW_PATH_PREFIX = "/api/events/"  # Zabbix의 느린 요청 item과 같은 기준 (stats 조회는 제외)


def _status(entry: dict) -> int | None:
    try:
        return int(entry.get("status"))
    except (TypeError, ValueError):
        return None


def _duration(entry: dict) -> float | None:
    try:
        return float(entry.get("duration_ms"))
    except (TypeError, ValueError):
        return None


def is_error(entry: dict) -> bool:
    status = _status(entry)
    return entry.get("level") == "ERROR" or (status is not None and status >= 500)


def is_slow(entry: dict) -> bool:
    duration = _duration(entry)
    return duration is not None and duration >= SLOW_MS and str(entry.get("path", "")).startswith(SLOW_PATH_PREFIX)


def matches_level(entry: dict, level: str) -> bool:
    status = _status(entry)
    if level == "all":
        return True
    if level == "error":
        return is_error(entry)
    if level == "warn":
        return status is not None and 400 <= status < 500
    return not is_error(entry) and not (status is not None and status >= 400)  # info


def describe(entry: dict) -> str:
    when = app_time(entry)
    stamp = when.strftime("%H:%M:%S") if when else "?"
    if entry.get("message") == "startup":
        extra = " ".join(f"{k}={entry[k]}" for k in ("migration", "error") if entry.get(k))
        return f"{stamp} {entry.get('level', '?')} startup {entry.get('event', '')} {extra}".strip()
    parts = [stamp, str(entry.get("level", "?"))]
    if entry.get("method"):
        parts.append(f"{entry['method']} {entry.get('path', '')}")
    elif entry.get("path"):
        parts.append(str(entry["path"]))
    if _status(entry) is not None:
        parts.append(f"status={_status(entry)}")
    if _duration(entry) is not None:
        parts.append(f"{_duration(entry):g}ms")
    if entry.get("message") not in (None, "request"):
        parts.append(str(entry["message"]))
    if entry.get("error"):
        parts.append(f"error={entry['error']}")
    return " ".join(parts)


def recent_lines(path: Path, lines: int) -> list[str]:
    """컨테이너 로그 대용: 수준과 상관없이 가장 최근 줄."""
    since = datetime.now(timezone.utc) - timedelta(minutes=MAX_MINUTES)
    try:
        entries, _ = recent_entries(Path(path), since, app_time)
    except FileNotFoundError:
        raise ValueError("the app log file does not exist yet") from None
    return [describe(e) for e in entries[:lines]]


def get_app_logs(
    path: Path, minutes: int = 10, level: str = "all", limit: int = 50, slow_ms: int | None = None,
    now: datetime | None = None,
) -> dict:
    if level not in LEVELS:
        raise ValueError(f"level must be one of: {', '.join(LEVELS)}")
    minutes = clamp(minutes, 1, MAX_MINUTES, 10)
    limit = clamp(limit, 1, MAX_LIMIT, 50)
    min_duration = float(clamp(slow_ms, 1, 600_000, 1)) if slow_ms is not None else None
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(minutes=minutes)

    try:
        entries, scan_limited = recent_entries(Path(path), since, app_time)
    except FileNotFoundError:
        raise ValueError("the app log file does not exist yet") from None

    classes = {"2xx": 0, "3xx": 0, "4xx": 0, "5xx": 0}
    durations = []
    for entry in entries:
        status = _status(entry)
        if status is not None:
            classes[f"{status // 100}xx"] = classes.get(f"{status // 100}xx", 0) + 1
        duration = _duration(entry)
        if duration is not None:
            durations.append(duration)
    summary = {
        "window_minutes": minutes,
        "total_lines": len(entries),
        "errors": sum(1 for e in entries if is_error(e)),
        "client_errors": classes["4xx"],
        "slow_requests": sum(1 for e in entries if is_slow(e)),
        "startup_events": sum(1 for e in entries if e.get("message") == "startup"),
        "status_classes": classes,
        "max_duration_ms": max(durations) if durations else None,
        "avg_duration_ms": round(sum(durations) / len(durations), 2) if durations else None,
    }

    selected = [e for e in entries if matches_level(e, level) and (min_duration is None or (_duration(e) or 0) >= min_duration)]
    return pack(
        "app.log",
        [describe(e) for e in selected[:limit]],
        summary=summary,
        level=level,
        matched=len(selected),
        more_available=len(selected) > limit or scan_limited,
        scan_limited=scan_limited,
    )
