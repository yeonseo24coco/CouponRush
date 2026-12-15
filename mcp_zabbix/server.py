"""Zabbix 조회용 MCP 서버 (Streamable HTTP). 읽기 전용 도구만 있다."""

import functools
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone

from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

from zabbix_client import call

HOST = os.environ.get("ZABBIX_HOST", "coupon-server")
MAX_PROBLEMS = 20
MAX_POINTS = 30
MAX_HISTORY_FETCH = 2000
MAX_MINUTES = 24 * 60
MAX_TEXT = 300
NUMERIC_TYPES = {0, 3}  # float, unsigned
SEVERITIES = ["not classified", "information", "warning", "average", "high", "disaster"]
COUPON_FIELDS = [
    "issued_count", "over_issued", "duplicate_users", "db_pool_in_use", "avg_response_ms_1m",
]
# scripts/zabbix_setup.py의 로그 정규식에 들어 있는 조각으로 어느 log.count item인지 알아본다.
ERROR_LOG_MARK = "level.: .ERROR"
SLOW_LOG_MARK = "duration_ms.: "
LOG_WINDOW_MINUTES = 5

SERVICE_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")
CONTAINER_KEY = re.compile(r'^docker\.container_info\.?([a-z_.]*)\["/?(.+)"\]$')
CONTAINER_SERVICE = re.compile(r"^couponrush(?:-zabbix)?-(.+)-\d+$")
MAX_CONTAINERS = 30
# 서버의 실제 값으로 확인한 것만 적는다 (app: 4, postgres: 3). 나머지는 템플릿의 값 매핑에서 읽는다.
KNOWN_HEALTH = {"3": "healthy", "4": "no healthcheck"}
HEALTHY_LABELS = {"healthy", "no healthcheck", "none"}

logger = logging.getLogger("mcp_zabbix")
_handler = logging.StreamHandler(sys.stdout)
_handler.setFormatter(logging.Formatter("%(message)s"))
logger.addHandler(_handler)
logger.setLevel(logging.INFO)
logger.propagate = False

mcp = MCPServer("zabbix-readonly")


def _iso(clock) -> str | None:
    if not int(clock or 0):
        return None
    return datetime.fromtimestamp(int(clock), timezone.utc).isoformat()


def _clip(text: str) -> str:
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + "...(truncated)"


def logged(func):
    """모든 도구 호출을 JSON 한 줄로 남긴다."""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        started = time.perf_counter()
        error = None
        try:
            return func(*args, **kwargs)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            logger.info(json.dumps({
                "time": datetime.now(timezone.utc).isoformat(),
                "tool": func.__name__,
                "args": {k: _clip(str(v)) for k, v in kwargs.items()} or [str(a) for a in args],
                "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                "ok": error is None,
                **({"error": _clip(error)} if error else {}),
            }, ensure_ascii=False))

    return wrapper


def _host_id() -> str:
    hosts = call("host.get", {"output": ["hostid"], "filter": {"host": [HOST]}})
    if not hosts:
        raise ValueError(f"host not found or not readable: {HOST}")
    return hosts[0]["hostid"]


def _items(host_id: str, **params) -> list[dict]:
    return call("item.get", {
        "output": ["itemid", "key_", "name", "value_type", "units", "lastvalue", "lastclock"],
        "hostids": host_id,
        **params,
    })


def _problems(host_id: str) -> list[dict]:
    return call("problem.get", {
        "output": ["eventid", "name", "severity", "clock", "acknowledged"],
        "hostids": host_id,
        "source": 0,
        "object": 0,
        "sortfield": ["eventid"],
        "sortorder": "DESC",
        "limit": 200,
    })


@mcp.tool()
@logged
def get_active_problems() -> dict:
    """coupon-server의 해결되지 않은 Zabbix Problem 목록(최신순, 최대 20개)."""
    problems = _problems(_host_id())
    return {
        "host": HOST,
        "total": len(problems),
        "problems": [
            {
                "name": _clip(p["name"]),
                "severity": SEVERITIES[int(p["severity"])],
                "since": _iso(p["clock"]),
                "acknowledged": p["acknowledged"] == "1",
            }
            for p in problems[:MAX_PROBLEMS]
        ],
    }


@mcp.tool()
@logged
def get_item_history(item_key: str, minutes: int = 10) -> dict:
    """item key의 최근 기록. 숫자는 min/max/avg 요약과 최근 30개, 문자는 최근 5개를 돌려준다.

    예: coupon.issued_count, coupon.avg_response_ms_1m, system.cpu.util. minutes는 1~1440.
    """
    minutes = max(1, min(int(minutes), MAX_MINUTES))
    items = _items(_host_id(), filter={"key_": item_key})
    if not items:
        raise ValueError(f"item key not found: {_clip(item_key)}")
    item = items[0]
    value_type = int(item["value_type"])
    rows = call("history.get", {
        "output": ["clock", "value"],
        "history": value_type,
        "itemids": item["itemid"],
        "time_from": int(time.time()) - minutes * 60,
        "sortfield": "clock",
        "sortorder": "DESC",
        "limit": MAX_HISTORY_FETCH,
    })
    result = {
        "key": item["key_"],
        "name": item["name"],
        "units": item["units"],
        "minutes": minutes,
        "count": len(rows),
        "truncated": len(rows) >= MAX_HISTORY_FETCH,
    }
    if value_type in NUMERIC_TYPES:
        values = [float(r["value"]) for r in rows]
        if values:
            result["summary"] = {
                "min": min(values),
                "max": max(values),
                "avg": round(sum(values) / len(values), 2),
            }
        recent = rows[:MAX_POINTS]
    else:
        recent = rows[:5]
    result["recent"] = [{"time": _iso(r["clock"]), "value": _clip(r["value"])} for r in recent]
    return result


def _log_counts(host_id: str, minutes: int = LOG_WINDOW_MINUTES) -> dict:
    """앱 로그 log.count item의 최근 N분 합계. item이 아직 없으면 None."""
    result = {"window_minutes": minutes, "errors": None, "slow_requests": None}
    for item in _items(host_id, search={"key_": "log.count["}):
        if ERROR_LOG_MARK in item["key_"]:
            field = "errors"
        elif SLOW_LOG_MARK in item["key_"]:
            field = "slow_requests"
        else:
            continue
        rows = call("history.get", {
            "output": ["clock", "value"], "history": int(item["value_type"]), "itemids": item["itemid"],
            "time_from": int(time.time()) - minutes * 60, "limit": MAX_HISTORY_FETCH,
        })
        result[field] = int(sum(float(r["value"]) for r in rows)) if int(item["lastclock"] or 0) else None
    return result


@mcp.tool()
@logged
def get_coupon_stats() -> dict:
    """쿠폰 서비스의 최신 지표(발급 수, 초과 발급 여부, 중복 사용자 수, 커넥션, 응답 시간)와 최근 5분 앱 로그 건수."""
    host_id = _host_id()
    keys = [f"coupon.{field}" for field in COUPON_FIELDS]
    latest = {i["key_"]: i for i in _items(host_id, filter={"key_": keys})}
    stats = {}
    for field in COUPON_FIELDS:
        item = latest.get(f"coupon.{field}")
        collected = item and _iso(item["lastclock"])
        stats[field] = {
            "value": item["lastvalue"] if collected else None,
            "collected_at": collected or None,
        }
    return {"host": HOST, "stats": stats, "log_counts": _log_counts(host_id)}


def _health_labels(items: list[dict]) -> dict[str, str]:
    """health 숫자의 뜻. 템플릿이 값 매핑을 주면 그것을 쓰고, 없으면 확인된 값만 쓴다."""
    labels = dict(KNOWN_HEALTH)
    for item in items:
        mappings = (item.get("valuemap") or {}).get("mappings") or []
        for mapping in mappings:
            labels[str(mapping.get("value"))] = str(mapping.get("newvalue"))
        if mappings:
            break
    return labels


def _container_view(name: str, fields: dict[str, dict], labels: dict[str, str]) -> dict:
    def value(kind):
        item = fields.get(kind)
        return item["lastvalue"] if item and int(item.get("lastclock") or 0) else None

    def as_int(raw):
        try:
            return int(float(raw))
        except (TypeError, ValueError):
            return None

    status = value("state.status")
    restarting = value("state.restarting") == "1"
    restart_count = as_int(value("restart_count"))
    exit_code = as_int(value("state.exitcode"))
    oom_killed = value("state.oomkilled") == "1"
    health_raw = value("state.health")
    health = labels.get(health_raw, f"unknown({health_raw})") if health_raw is not None else None
    error = value("state.error") or None

    attention = []
    if status is not None and status != "running":
        attention.append(f"status={status}")
    if restarting:
        attention.append("restarting")
    if restart_count:
        attention.append(f"restarted {restart_count} times")
    if oom_killed:
        attention.append("oom killed")
    if health is not None and health not in HEALTHY_LABELS:
        attention.append(f"health={health}")
    if exit_code not in (None, 0) and status != "running":
        attention.append(f"exit code {exit_code}")
    if error:
        attention.append("error reported")

    match = CONTAINER_SERVICE.match(name)
    stamps = [int(i.get("lastclock") or 0) for i in fields.values()]
    return {
        "container": _clip(name),
        "service": match.group(1) if match else None,
        "status": status,
        "restarting": restarting,
        "restart_count": restart_count,
        "exit_code": exit_code,
        "oom_killed": oom_killed,
        "health": health,
        "error": _clip(error) if error else None,
        "collected_at": _iso(max(stamps)) if stamps else None,
        "attention": attention,
    }


@mcp.tool()
@logged
def get_container_status(service: str = "") -> dict:
    """컨테이너 상태(재시작 횟수, 종료 코드, OOM, health). Zabbix Docker 템플릿이 수집한 값이다.

    service는 compose 서비스 이름(app, postgres, zabbix-server 등). 비우면 전체. attention이 비어 있지 않은 컨테이너를 먼저 보여준다.
    """
    service = (service or "").strip()
    if service and not SERVICE_PATTERN.match(service):
        raise ValueError("service must look like a compose service name, for example: app, postgres")
    host_id = _host_id()
    try:
        items = _items(host_id, search={"key_": "docker.container_info"}, selectValueMap="extend")
    except Exception:  # 값 매핑 조회가 안 되는 Zabbix 버전이면 확인된 값만 쓴다
        items = _items(host_id, search={"key_": "docker.container_info"})

    labels = _health_labels(items)
    grouped: dict[str, dict[str, dict]] = {}
    for item in items:
        match = CONTAINER_KEY.match(item["key_"])
        if match and match.group(1) in ("state.status", "state.restarting", "restart_count", "state.exitcode",
                                        "state.oomkilled", "state.health", "state.error"):
            grouped.setdefault(match.group(2), {})[match.group(1)] = item

    containers = [_container_view(name, fields, labels) for name, fields in sorted(grouped.items())]
    if service:
        containers = [c for c in containers if c["service"] == service or c["container"].lstrip("/") == service]
    containers.sort(key=lambda c: (not c["attention"], c["container"]))
    return {
        "host": HOST,
        "total": len(containers),
        "needs_attention": sum(1 for c in containers if c["attention"]),
        "containers": containers[:MAX_CONTAINERS],
    }


@mcp.tool()
@logged
def get_host_summary() -> dict:
    """coupon-server 요약: CPU, 메모리, DB 연결, health 응답 시간, 컨테이너 상태, Problem 수."""
    host_id = _host_id()
    keys = {
        "cpu_util_pct": "system.cpu.util",
        "memory_util_pct": "vm.memory.util",
        "postgres_connections": "coupon.pg.connections",
    }
    latest = {i["key_"]: i for i in _items(host_id, filter={"key_": list(keys.values())})}
    summary = {
        name: (latest[key]["lastvalue"] if key in latest and int(latest[key]["lastclock"]) else None)
        for name, key in keys.items()
    }

    health = _items(host_id, search={"key_": "web.page.perf"})
    summary["health_response_s"] = (
        health[0]["lastvalue"] if health and int(health[0]["lastclock"]) else None
    )

    states = _items(host_id, search={"key_": "docker.container_info.state.status"})
    summary["containers"] = [
        # key는 docker.container_info.state.status["/컨테이너이름"] 모양이다.
        {"name": _clip(i["key_"].split('"')[1].lstrip("/")), "status": i["lastvalue"] or None}
        for i in states[:MAX_PROBLEMS]
    ]

    counts: dict[str, int] = {}
    for problem in _problems(host_id):
        severity = SEVERITIES[int(problem["severity"])]
        counts[severity] = counts.get(severity, 0) + 1
    summary["problems_by_severity"] = counts
    return {"host": HOST, **summary}


def main() -> None:
    port = int(os.environ.get("MCP_LISTEN_PORT", "8000"))
    # Host 헤더 검사: 로컬 또는 SSH 터널(localhost)과 compose 네트워크 이름만 허용한다.
    hosts = os.environ.get(
        "MCP_ALLOWED_HOSTS", "localhost:*,127.0.0.1:*,mcp-zabbix:*"
    ).split(",")
    mcp.run(
        transport="streamable-http",
        host="0.0.0.0",
        port=port,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=hosts,
            allowed_origins=[f"http://{h}" for h in hosts],
        ),
    )


if __name__ == "__main__":
    main()
