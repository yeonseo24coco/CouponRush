"""컨테이너 상태는 Docker가 아니라 Zabbix(Docker 템플릿 수집 값)에서 가져온다.

내부 네트워크로 mcp-zabbix의 읽기 전용 도구를 부른다. 별도의 Zabbix 토큰이나 Docker 소켓이 필요 없다.
mcp-zabbix가 응답하지 않아도 로그 조회는 계속 된다.
"""

import asyncio
import json
import os
from typing import Any

from mcp import Client

from agents.common.redact import clean_line

DEFAULT_URL = "http://mcp-zabbix:8000/mcp"


def _clean(value: Any) -> Any:
    if isinstance(value, str):
        return clean_line(value, 200)
    if isinstance(value, list):
        return [_clean(v) for v in value]
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()}
    return value


async def fetch(service: str, url: str | None = None, timeout: float = 10.0) -> dict:
    url = url or os.environ.get("MCP_ZABBIX_URL", DEFAULT_URL)
    try:
        async with asyncio.timeout(timeout):
            async with Client(url) as client:
                result = await client.call_tool("get_container_status", {"service": service})
    except TimeoutError:
        return {"available": False, "error": f"mcp-zabbix did not answer within {timeout:g}s"}
    except BaseExceptionGroup as group:
        leaf = group
        while isinstance(leaf, BaseExceptionGroup) and leaf.exceptions:
            leaf = leaf.exceptions[0]
        return {"available": False, "error": clean_line(f"mcp-zabbix unreachable: {type(leaf).__name__}: {leaf}", 200)}
    except OSError as exc:
        return {"available": False, "error": clean_line(f"mcp-zabbix unreachable: {exc}", 200)}

    text = "".join(getattr(block, "text", "") for block in result.content)
    if result.is_error:
        return {"available": False, "error": clean_line(text, 200)}
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return {"available": False, "error": "mcp-zabbix returned a non-JSON answer"}
    containers = data.get("containers") or []
    if not containers:
        return {"available": True, "found": False, "note": "Zabbix has no container data for this service yet"}
    return {"available": True, "found": True, **_clean(containers[0])}
