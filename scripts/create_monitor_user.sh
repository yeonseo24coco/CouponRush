#!/usr/bin/env bash
# 쿠폰 DB에 읽기 전용 모니터링 계정(zbx_monitor, pg_monitor 역할)을 만든다. 여러 번 실행해도 된다.
set -euo pipefail
cd "$(dirname "$0")/.."

password=$(grep -m1 '^PG_MONITOR_PASSWORD=' .env.zabbix | cut -d= -f2- | tr -d '\r')
[ -n "$password" ] || { echo "PG_MONITOR_PASSWORD is empty in .env.zabbix" >&2; exit 1; }
case "$password" in *[!A-Za-z0-9_-]*) echo "use only A-Za-z0-9_- in PG_MONITOR_PASSWORD" >&2; exit 1 ;; esac

# 비밀번호는 명령행 인자가 아니라 표준입력으로 넘긴다.
docker compose exec -T postgres sh -c 'psql -q -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<SQL
DO \$\$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'zbx_monitor') THEN
    CREATE ROLE zbx_monitor LOGIN;
  END IF;
END \$\$;
ALTER ROLE zbx_monitor WITH LOGIN PASSWORD '$password';
GRANT pg_monitor TO zbx_monitor;
SQL
echo "zbx_monitor ready"
