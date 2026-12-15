"""SQL 마이그레이션 실행기.

`create_all`은 이미 있는 테이블을 바꾸지 않으므로, 이미 운영 중인 DB의 스키마 변경은
`app/migrations/`의 SQL 파일로 적용한다.

- 파일 이름은 `0001_설명.sql`처럼 번호 순으로 정렬되는 이름이다.
- 아직 적용되지 않은 파일만 번호 순으로 실행하고, 파일 하나는 트랜잭션 하나로 실행한다.
- 적용한 파일은 `schema_migrations` 표에 기록한다.
- 같은 SQL이 새 DB(create_all이 먼저 만든 경우)에서도 오류 없이 지나가도록 여러 번 실행해도
  안전하게(idempotent) 쓴다.
- 실패하면 오류를 출력하고 비정상 종료한다. 앱은 뜨지 않는다.
"""

import logging
import sys
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.engine import Engine

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
logger = logging.getLogger("coupon")


def run(engine: Engine, directory: Path = MIGRATIONS_DIR) -> list[str]:
    """적용한 마이그레이션 이름 목록을 돌려준다."""
    files = sorted(directory.glob("*.sql"))

    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE IF NOT EXISTS schema_migrations ("
                "version TEXT PRIMARY KEY, "
                "applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"
            )
        )
        done = {row[0] for row in connection.execute(text("SELECT version FROM schema_migrations"))}

    applied = []
    for path in files:
        if path.name in done:
            continue
        sql = path.read_text(encoding="utf-8")
        try:
            with engine.begin() as connection:
                # 여러 문장을 한 번에 실행하려고 드라이버에 그대로 넘긴다.
                connection.exec_driver_sql(sql.replace("%", "%%"))
                connection.execute(
                    text("INSERT INTO schema_migrations (version) VALUES (:version)"),
                    {"version": path.name},
                )
        except Exception as exc:
            print(f"MIGRATION FAILED: {path.name}: {exc}", file=sys.stderr)
            # 컨테이너 stdout을 못 읽는 도구도 원인을 볼 수 있게 앱 로그 파일에도 남긴다.
            logger.error(
                "startup",
                extra={"fields": {"event": "migration_failed", "migration": path.name, "error": str(exc)[:500]}},
            )
            raise SystemExit(1) from exc
        print(f"migration applied: {path.name}")
        logger.info("startup", extra={"fields": {"event": "migration_applied", "migration": path.name}})
        applied.append(path.name)
    return applied
