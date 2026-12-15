"""Zabbix 조회용 MCP 서버 (Streamable HTTP). 읽기 전용 도구만 있다."""

import functools
import json
import logging
import os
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


@mcp.tool()
@logged
def get_coupon_stats() -> dict:
    """쿠폰 서비스의 최신 지표(발급 수, 초과 발급 여부, 중복 사용자 수, 커넥션, 응답 시간)."""
    keys = [f"coupon.{field}" for field in COUPON_FIELDS]
    latest = {i["key_"]: i for i in _items(_host_id(), filter={"key_": keys})}
    stats = {}
    for field in COUPON_FIELDS:
        item = latest.get(f"coupon.{field}")
        collected = item and _iso(item["lastclock"])
        stats[field] = {
            "value": item["lastvalue"] if collected else None,
            "collected_at": collected or None,
        }
    return {"host": HOST, "stats": stats}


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
