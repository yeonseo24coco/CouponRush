#!/usr/bin/env python3
"""Zabbix 7.0에 coupon-server 호스트, item, trigger를 만든다. 여러 번 실행해도 된다.

표준 라이브러리만 사용한다. 설정은 .env, .env.zabbix, 환경변수(우선)에서 읽는다.
인증: ZABBIX_API_TOKEN이 있으면 사용하고, 없으면 사용자 이름과 비밀번호를 묻는다.

  python3 scripts/zabbix_setup.py
  python3 scripts/zabbix_setup.py --create-mcp-token   # MCP용 읽기 전용 토큰도 만든다
"""

import argparse
import getpass
import json
import os
import secrets
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOST = "coupon-server"
HOST_GROUP = "CouponRush"
TEMPLATES = ["Linux by Zabbix agent", "Docker by Zabbix agent 2"]
MCP_NAME = "mcp-reader"

# ---- 앱 로그 수집 (agent2 능동 점검, log.count) ---------------------------------------------
# 앱의 JSON 로그 한 줄: {"time": ..., "level": "INFO", ..., "path": "/api/events/1/issue", "status": 201, "duration_ms": 12.3}
# 정규식은 PCRE이다. item key 안에 그대로 들어가므로 큰따옴표와 중괄호를 쓰지 않는다
# ("." 하나가 따옴표 한 글자를 대신한다).
APP_LOG_PATH = "/var/log/coupon/app.log"  # docker-compose.zabbix.yml에서 ./logs를 읽기 전용으로 마운트한 위치
ERROR_PATTERN = r"level.: .ERROR|status.: 5[0-9][0-9][^0-9]"  # ERROR 레벨 줄 또는 5xx 응답 줄
SLOW_PATTERN = r"path.: ./api/events/.*duration_ms.: ([2-9][0-9][0-9][0-9]|[1-9][0-9][0-9][0-9][0-9]+)[^0-9]"  # 2000ms 이상
LOG_ITEMS = [
    ("App log: error lines", ERROR_PATTERN),
    ("App log: slow request lines (>= 2s)", SLOW_PATTERN),
]


def log_count_key(pattern: str) -> str:
    """log.count[file,regexp,encoding,maxproclines,mode]. mode=skip은 새 item이 과거 로그를 한꺼번에 세지 않게 한다."""
    return f'log.count["{APP_LOG_PATH}","{pattern}",,,skip]'


ERROR_LOG_KEY = log_count_key(ERROR_PATTERN)
SLOW_LOG_KEY = log_count_key(SLOW_PATTERN)

# item type
AGENT, ZABBIX_ACTIVE, DEPENDENT, HTTP_AGENT = 0, 7, 18, 19
# value type
FLOAT, UNSIGNED, TEXT = 0, 3, 4
# preprocessing type
BOOL_TO_DECIMAL, JSONPATH = 6, 12
# trigger priority
WARNING, AVERAGE, HIGH = 2, 3, 4


def load_env() -> dict:
    env = {}
    for name in (".env", ".env.zabbix"):
        path = ROOT / name
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                env[key.strip()] = value.strip()
    env.update(os.environ)
    return env


class Zabbix:
    def __init__(self, url: str):
        self.url = url
        self.token = None

    def call(self, method: str, params):
        headers = {"Content-Type": "application/json-rpc"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        body = json.dumps({"jsonrpc": "2.0", "method": method, "params": params, "id": 1})
        request = urllib.request.Request(self.url, data=body.encode(), headers=headers)
        with urllib.request.urlopen(request, timeout=60) as response:
            payload = json.load(response)
        if "error" in payload:
            error = payload["error"]
            raise RuntimeError(f"{method}: {error.get('message')} {error.get('data')}")
        return payload["result"]


def ensure_group(api: Zabbix) -> str:
    found = api.call("hostgroup.get", {"filter": {"name": [HOST_GROUP]}})
    if found:
        return found[0]["groupid"]
    return api.call("hostgroup.create", {"name": HOST_GROUP})["groupids"][0]


def ensure_host(api: Zabbix, group_id: str) -> tuple[str, str]:
    templates = api.call(
        "template.get", {"output": ["templateid", "host"], "filter": {"host": TEMPLATES}}
    )
    missing = set(TEMPLATES) - {t["host"] for t in templates}
    if missing:
        raise RuntimeError(f"template not found: {', '.join(sorted(missing))}")
    template_ids = [{"templateid": t["templateid"]} for t in templates]

    found = api.call("host.get", {"output": ["hostid"], "filter": {"host": [HOST]}})
    if found:
        host_id = found[0]["hostid"]
        api.call("host.update", {"hostid": host_id, "templates": template_ids})
    else:
        interface = {"type": 1, "main": 1, "useip": 0, "ip": "",
                     "dns": "zabbix-agent2", "port": "10050"}
        host_id = api.call("host.create", {
            "host": HOST,
            "groups": [{"groupid": group_id}],
            "interfaces": [interface],
            "templates": template_ids,
        })["hostids"][0]

    interfaces = api.call("hostinterface.get", {"hostids": host_id, "filter": {"type": 1}})
    return host_id, interfaces[0]["interfaceid"]


def ensure_macro(api: Zabbix, host_id: str, macro: str, value: str, secret: bool = False,
                 overwrite: bool = True) -> None:
    params = {"macro": macro, "value": value, "type": 1 if secret else 0}
    found = api.call("usermacro.get", {"hostids": host_id, "filter": {"macro": macro}})
    if not found:
        api.call("usermacro.create", {"hostid": host_id, **params})
    elif overwrite:
        api.call("usermacro.update", {"hostmacroid": found[0]["hostmacroid"], **params})


def ensure_item(api: Zabbix, host_id: str, item: dict) -> str:
    found = api.call(
        "item.get", {"output": ["itemid"], "hostids": host_id, "filter": {"key_": item["key_"]}}
    )
    if found:
        api.call("item.update", {"itemid": found[0]["itemid"], **item})
        return found[0]["itemid"]
    return api.call("item.create", {"hostid": host_id, **item})["itemids"][0]


def ensure_items(api: Zabbix, host_id: str, interface_id: str, env: dict) -> None:
    app_url = env.get("ZABBIX_APP_URL", "http://app:8000")

    stats_id = ensure_item(api, host_id, {
        "name": "Coupon stats (raw JSON)",
        "key_": "coupon.stats",
        "type": HTTP_AGENT,
        "value_type": TEXT,
        "url": f"{app_url}/api/admin/stats/1",
        "headers": [{"name": "X-Admin-Token", "value": "{$COUPON.ADMIN_TOKEN}"}],
        "delay": "10s",
        # 부하 중에는 stats 응답이 3초를 넘는다.
        "timeout": "10s",
        "history": "1d",
    })
    fields = [
        ("issued_count", "Coupons issued", UNSIGNED, "", []),
        ("over_issued", "Coupon over-issued (0/1)", UNSIGNED, "", [BOOL_TO_DECIMAL]),
        ("duplicate_users", "Users with duplicate coupons", UNSIGNED, "", []),
        ("db_pool_in_use", "DB pool connections in use (one worker)", UNSIGNED, "", []),
        ("avg_response_ms_1m", "Issue API average response, 1m", FLOAT, "ms", []),
    ]
    for field, name, value_type, units, extra in fields:
        steps = [{"type": JSONPATH, "params": f"$.{field}"}]
        steps += [{"type": step, "params": ""} for step in extra]
        for step in steps:
            step.update({"error_handler": 0, "error_handler_params": ""})
        ensure_item(api, host_id, {
            "name": name,
            "key_": f"coupon.{field}",
            "type": DEPENDENT,
            "master_itemid": stats_id,
            "value_type": value_type,
            "units": units,
            "preprocessing": steps,
        })

    ensure_item(api, host_id, {
        "name": "Health check response time",
        "key_": f'web.page.perf["{app_url}/health"]',
        "type": AGENT,
        "interfaceid": interface_id,
        "value_type": FLOAT,
        "units": "s",
        "delay": "10s",
    })

    pg_id = ensure_item(api, host_id, {
        "name": "PostgreSQL connections (raw JSON)",
        "key_": 'pgsql.connections["tcp://postgres:5432","zbx_monitor",'
                f'"{{$PG.PASSWORD}}","{env.get("POSTGRES_DB", "coupon")}"]',
        "type": AGENT,
        "interfaceid": interface_id,
        "value_type": TEXT,
        "delay": "30s",
        "history": "1d",
    })
    ensure_item(api, host_id, {
        "name": "PostgreSQL connections total",
        "key_": "coupon.pg.connections",
        "type": DEPENDENT,
        "master_itemid": pg_id,
        "value_type": UNSIGNED,
        "preprocessing": [{"type": JSONPATH, "params": "$.total",
                           "error_handler": 0, "error_handler_params": ""}],
    })


def ensure_log_items(api: Zabbix, host_id: str) -> None:
    for name, pattern in LOG_ITEMS:
        ensure_item(api, host_id, {
            "name": name,
            "key_": log_count_key(pattern),
            "type": ZABBIX_ACTIVE,  # log.count는 능동 점검에서만 동작한다
            "value_type": UNSIGNED,
            "delay": "1m",  # 센 값은 직전 점검 이후의 새 줄이라 주기에 따라 달라진다
            "history": "30d",
        })


def ensure_triggers(api: Zabbix, host_id: str) -> None:
    triggers = [
        ("Coupon over-issued", f"last(/{HOST}/coupon.over_issued)=1", HIGH),
        ("Duplicate coupons issued", f"last(/{HOST}/coupon.duplicate_users)>0", HIGH),
        ("Issue API average response is slow",
         f"last(/{HOST}/coupon.avg_response_ms_1m)>{{$COUPON.AVG_MS.WARN}}", WARNING),
        ("App log error spike",
         f"sum(/{HOST}/{ERROR_LOG_KEY},5m)>={{$COUPON.LOG_ERR.WARN}}", AVERAGE),
        ("CPU 5m average is high",
         f"avg(/{HOST}/system.cpu.util,5m)>={{$CPU.AVG5M.WARN}}", WARNING),
    ]
    for description, expression, priority in triggers:
        params = {"description": description, "expression": expression, "priority": priority}
        found = api.call("trigger.get", {
            "output": ["triggerid"], "hostids": host_id,
            "filter": {"description": [description]},
        })
        if found:
            api.call("trigger.update", {"triggerid": found[0]["triggerid"], **params})
        else:
            api.call("trigger.create", params)


def save_env_value(path: Path, key: str, value: str) -> None:
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    lines = [line for line in lines if not line.startswith(f"{key}=")]
    path.write_text("\n".join([*lines, f"{key}={value}"]) + "\n", encoding="utf-8", newline="\n")


def create_mcp_token(api: Zabbix, group_id: str) -> None:
    """CouponRush 호스트 그룹을 읽기만 하는 사용자와 API 토큰을 만든다."""
    found = api.call("usergroup.get", {"filter": {"name": [MCP_NAME]}})
    rights = [{"id": group_id, "permission": 2}]  # 2 = read-only
    if found:
        usergroup_id = found[0]["usrgrpid"]
        api.call("usergroup.update", {"usrgrpid": usergroup_id, "hostgroup_rights": rights})
    else:
        usergroup_id = api.call(
            "usergroup.create", {"name": MCP_NAME, "hostgroup_rights": rights}
        )["usrgrpids"][0]

    found = api.call("user.get", {"output": ["userid"], "filter": {"username": [MCP_NAME]}})
    if found:
        user_id = found[0]["userid"]
    else:
        role = api.call("role.get", {"output": ["roleid"], "filter": {"name": ["User role"]}})
        user_id = api.call("user.create", {
            "username": MCP_NAME,
            "passwd": secrets.token_urlsafe(32),  # 저장하지 않는다. 토큰으로만 접속한다.
            "roleid": role[0]["roleid"],
            "usrgrps": [{"usrgrpid": usergroup_id}],
        })["userids"][0]

    found = api.call("token.get", {"output": ["tokenid"], "userids": user_id,
                                   "filter": {"name": MCP_NAME}})
    token_id = (found[0]["tokenid"] if found else
                api.call("token.create", {"name": MCP_NAME, "userid": user_id})["tokenids"][0])
    token = api.call("token.generate", [token_id])[0]["token"]
    save_env_value(ROOT / ".env.zabbix", "MCP_ZABBIX_TOKEN", token)
    print("MCP_ZABBIX_TOKEN saved to .env.zabbix (run docker compose up -d again to apply)")


def run_discovery_now(api: Zabbix, host_id: str) -> None:
    """Docker 컨테이너 discovery를 바로 실행해 달라고 요청한다(기본 주기를 기다리지 않도록)."""
    rules = api.call("discoveryrule.get", {
        "output": ["itemid"], "hostids": host_id, "search": {"key_": "docker.containers.discovery"},
    })
    if rules:
        api.call("task.create", [{"type": 6, "request": {"itemid": r["itemid"]}} for r in rules])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--create-mcp-token", action="store_true")
    args = parser.parse_args()

    env = load_env()
    admin_token = env.get("ADMIN_TOKEN")
    pg_password = env.get("PG_MONITOR_PASSWORD")
    if not admin_token or not pg_password:
        sys.exit("ADMIN_TOKEN (.env) and PG_MONITOR_PASSWORD (.env.zabbix) are required")

    default_url = f"http://localhost:{env.get('ZABBIX_WEB_PORT', '8080')}/api_jsonrpc.php"
    api = Zabbix(env.get("ZABBIX_URL", default_url))
    version = api.call("apiinfo.version", [])
    print("Zabbix API", version)
    if not version.startswith("7.0"):
        print("warning: this script was written for Zabbix 7.0", file=sys.stderr)

    if env.get("ZABBIX_API_TOKEN"):
        api.token = env["ZABBIX_API_TOKEN"]
    else:
        username = env.get("ZABBIX_USER") or input("Zabbix username: ")
        password = env.get("ZABBIX_PASSWORD") or getpass.getpass("Zabbix password: ")
        api.token = api.call("user.login", {"username": username, "password": password})

    group_id = ensure_group(api)
    host_id, interface_id = ensure_host(api, group_id)
    ensure_macro(api, host_id, "{$COUPON.ADMIN_TOKEN}", admin_token, secret=True)
    ensure_macro(api, host_id, "{$PG.PASSWORD}", pg_password, secret=True)
    # 임계값은 화면에서 바꾼 값을 다시 덮어쓰지 않는다.
    ensure_macro(api, host_id, "{$COUPON.AVG_MS.WARN}", "2000", overwrite=False)
    ensure_macro(api, host_id, "{$CPU.AVG5M.WARN}", "90", overwrite=False)
    ensure_macro(api, host_id, "{$COUPON.LOG_ERR.WARN}", "10", overwrite=False)
    ensure_items(api, host_id, interface_id, env)
    ensure_log_items(api, host_id)
    ensure_triggers(api, host_id)
    run_discovery_now(api, host_id)
    print(f"host {HOST} is configured")

    if args.create_mcp_token:
        create_mcp_token(api, group_id)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, urllib.error.URLError) as exc:
        sys.exit(f"error: {exc}")
