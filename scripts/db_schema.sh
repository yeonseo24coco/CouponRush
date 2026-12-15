#!/usr/bin/env bash
# 실행 중인 DB의 실제 테이블 정의와 적용된 마이그레이션을 보여준다. 읽기만 한다.
set -euo pipefail
cd "$(dirname "$0")/.."
docker compose exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
\echo '== coupon_event'
\d coupon_event
\echo '== issued_coupon'
\d issued_coupon
\echo '== schema_migrations'
SELECT version, applied_at FROM schema_migrations ORDER BY version;
SQL
