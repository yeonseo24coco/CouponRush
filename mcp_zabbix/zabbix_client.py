"""읽기 전용 Zabbix JSON-RPC 클라이언트."""

import json
import os
import urllib.request

# 여기에 없는 메서드는 보내지 않는다. 조회 메서드만 넣는다.
ALLOWED_METHODS = frozenset({"host.get", "item.get", "history.get", "problem.get"})


class ZabbixError(RuntimeError):
    pass


def call(method: str, params: dict):
    if method not in ALLOWED_METHODS:
        raise ZabbixError(f"method not allowed: {method}")
    token = os.environ.get("ZABBIX_API_TOKEN")
    if not token:
        raise ZabbixError("ZABBIX_API_TOKEN is not set")

    body = json.dumps({"jsonrpc": "2.0", "method": method, "params": params, "id": 1})
    request = urllib.request.Request(
        os.environ["ZABBIX_URL"],
        data=body.encode(),
        headers={"Content-Type": "application/json-rpc", "Authorization": f"Bearer {token}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            payload = json.load(response)
    except (OSError, ValueError) as exc:
        raise ZabbixError(f"cannot reach Zabbix: {exc}") from exc
    if "error" in payload:
        error = payload["error"]
        raise ZabbixError(f"{method}: {error.get('message')} {error.get('data')}")
    return payload["result"]
