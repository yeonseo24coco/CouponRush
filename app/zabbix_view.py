"""Zabbix의 진행 중 Problem을 읽는다 (읽기 전용 API 토큰, 설정이 있을 때만)."""

import json
import urllib.request
from datetime import datetime, timezone

from app.config import settings

SEVERITY = {"0": "Info", "1": "Info", "2": "Warning", "3": "Average", "4": "High", "5": "Disaster"}
TIMEOUT_S = 3


def _call(method: str, params: dict) -> list:
    body = json.dumps({"jsonrpc": "2.0", "method": method, "params": params, "id": 1}).encode()
    request = urllib.request.Request(
        settings.zabbix_url, data=body,
        headers={"Content-Type": "application/json-rpc", "Authorization": f"Bearer {settings.zabbix_api_token}"},
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
        payload = json.load(response)
    if "error" in payload:
        raise RuntimeError(payload["error"].get("data") or payload["error"].get("message"))
    return payload["result"]


def active_problems() -> dict:
    """{"available": bool, "problems": [...], "error": str|None}"""
    if not settings.zabbix_url or not settings.zabbix_api_token:
        return {"available": False, "problems": [], "error": "Zabbix 연결 설정이 없습니다"}
    try:
        rows = _call("problem.get", {"output": ["name", "severity", "clock"], "recent": False,
                                      "sortfield": ["eventid"], "sortorder": "DESC", "limit": 20})
    except Exception as exc:  # 네트워크, 인증, 응답 형식 어느 쪽이든 화면은 계속 보여 준다
        return {"available": False, "problems": [], "error": f"{type(exc).__name__}"}
    now = datetime.now(timezone.utc).timestamp()
    problems = []
    for row in rows:
        started = float(row.get("clock") or now)
        problems.append({
            "severity": SEVERITY.get(str(row.get("severity")), "Info"), "name": str(row.get("name", ""))[:120],
            "started_at": datetime.fromtimestamp(started, timezone.utc).isoformat(),
            "duration_s": max(0, int(now - started)),
        })
    return {"available": True, "problems": problems, "error": None}
