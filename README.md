# CouponRush — 선착순 쿠폰 발급 서비스

Zabbix 모니터링 + MCP + A2A Agent 협업 숙제용 프로젝트.

## 시연

Agent 둘이 장애를 감지하고 고치는 과정을 실제 서버에서 돌린 기록입니다.

**[캡처로 보기: 장애 발생부터 해결까지](docs/demo/README.md)**

[![수정 전과 후 비교](docs/demo/08-before-after.png)](docs/demo/README.md)

## 시연용 결함

이 서비스에는 시연용 결함이 있어 실제 서비스에 쓰면 안 됩니다. 설명은 [docs/intended-bug.md](docs/intended-bug.md)에 있습니다.

## 배포, 모니터링, MCP

서버 배포(GitHub Actions), Zabbix 설정, MCP 서버 사용법과 확인 체크리스트는 [docs/deploy.md](docs/deploy.md)에 있습니다.

| 경로 | 내용 |
|---|---|
| `docker-compose.zabbix.yml` | Zabbix server, web, DB, agent2, MCP 서버 |
| `scripts/zabbix_setup.py` | 호스트, item, trigger를 API로 설정 |
| `mcp_zabbix/` | 읽기 전용 MCP 서버 (Streamable HTTP) |
| `load/coupon_dup.js`, `load/coupon_sustain.js` | 중복 발급, 지속 부하 |
| `agents/` | Watcher(서버, 감시)와 Fixer(내 PC, 수정) A2A Agent, 폭주 방지 `guard.py` |
| `docs/demo-runbook.md` | Agent 시연 절차, 재시험 절차, 비상 정지 |
| `docs/agent-design.md` | 배포 Agent, 총괄 Agent 설계 (구현하지 않음) |
| `docs/intended-bug.md` | 시연용 결함 설명 (발표 자료, Fixer 접근 범위 밖) |
| `scripts/a2a_log_to_md.py` | A2A 로그를 제출용 Markdown으로 변환 |
| `scripts/db_schema.sh` | 실행 중인 DB의 테이블 정의와 적용된 마이그레이션 확인 |

Agent 단위 시험:

```powershell
py -m venv .venv
.venv\Scripts\python -m pip install -r agents\requirements-dev.txt
.venv\Scripts\python -m pytest
```

## 실행

필요한 것: Docker Desktop

```powershell
Copy-Item .env.example .env
```

`.env`에서 `POSTGRES_PASSWORD`와 `ADMIN_TOKEN`을 채운 뒤:

```powershell
docker compose up -d --build
```

- 화면: http://localhost:8000
- API 문서: http://localhost:8000/docs
- 종료: `docker compose down` (DB까지 지우려면 `docker compose down -v`)

시작할 때 테스트 이벤트(`id=1`, 100장, 즉시 오픈)가 없으면 만듭니다.
`POSTGRES_PASSWORD`는 DB 볼륨을 처음 만들 때만 적용됩니다. 바꾸려면 `docker compose down -v` 후 다시 띄우세요.

## API

쿠폰 발급과 내 쿠폰 조회는 로그인(`/api/auth/signup`, `/api/auth/login`)이 필요합니다. `user_id`를 직접 지정하는 발급은 `X-Admin-Token`이 있을 때만 됩니다 (부하 시험, 장애 시연용).

| 메서드 | 경로 | 설명 |
|---|---|---|
| POST | `/api/events/{event_id}/issue` | 발급. body `{"user_id": "..."}` |
| GET | `/api/events/{event_id}` | 이벤트 정보와 남은 수량 |
| GET | `/api/admin/stats/{event_id}` | `total_quantity`, `issued_count`, `over_issued`, `duplicate_users`, `db_pool_in_use`, `avg_response_ms_1m` |
| POST | `/api/admin/reset/{event_id}` | 발급 내역 삭제, 수량 100으로 복구 |
| GET | `/health` | 앱 생존 확인 (DB는 조회하지 않음) |

`/api/admin/*`은 `X-Admin-Token` 헤더가 `.env`의 `ADMIN_TOKEN`과 같아야 합니다. 다르면 403입니다.

발급 응답: `201` 성공, `409 SOLD_OUT` / `409 ALREADY_ISSUED`, `403 NOT_OPEN_YET`,
`404 EVENT_NOT_FOUND`, `503 DB_POOL_EXHAUSTED`(커넥션을 `DB_POOL_TIMEOUT`초 안에 못 얻음).

### stats의 모니터링 필드

| 필드 | 기준 | 설명 |
|---|---|---|
| `db_pool_in_use` | **worker 1개** | stats 요청을 처리한 worker에서 체크아웃된 커넥션 수 (0 ~ `DB_POOL_SIZE` + `DB_MAX_OVERFLOW`). stats 자신이 쓰는 커넥션은 빼고 셉니다. |
| `avg_response_ms_1m` | 전체 worker | 최근 60초 동안 끝난 이 이벤트의 발급 요청 평균 응답 시간(ms). 409, 503 응답도 포함하고, 요청이 없으면 0입니다. |

- `db_pool_in_use`는 전체 합계가 아닙니다. 어느 worker가 응답할지 정해져 있지 않아 호출마다 다른 worker의 값이 나옵니다.
- `avg_response_ms_1m`은 `LOG_FILE`을 뒤에서부터 읽어 계산합니다. 로그 파일을 비우면 값도 초기화됩니다. reset API는 이 값을 지우지 않습니다.
- reset API의 응답에는 이 두 필드가 없습니다.

### 호출 예 (PowerShell)

`.env`의 토큰을 읽어 둡니다.

```powershell
$token = ((Get-Content -Encoding utf8 .env | Where-Object { $_ -like 'ADMIN_TOKEN=*' }) -split '=', 2)[1]
```

```powershell
Invoke-RestMethod -Method Post http://localhost:8000/api/events/1/issue -ContentType 'application/json' -Headers @{ 'X-Admin-Token' = $token } -Body '{"user_id":"u1"}'
```

```powershell
Invoke-RestMethod http://localhost:8000/api/admin/stats/1 -Headers @{ 'X-Admin-Token' = $token }
```

```powershell
Invoke-RestMethod -Method Post http://localhost:8000/api/admin/reset/1 -Headers @{ 'X-Admin-Token' = $token }
```

## 부하 테스트 (k6)

`load/coupon_rush.js`는 서로 다른 `user_id` 1000개를 동시에 보내고, 끝나면 stats를 출력합니다.
`user_id`가 모두 다르므로 이 스크립트로는 중복 발급이 아니라 초과 발급만 재현됩니다.
실행 전에 reset을 하세요.

k6를 설치하지 않고 Docker로 실행 (`$token`은 위에서 읽은 값):

```powershell
docker run --rm --network couponrush_default -v "${PWD}/load:/load:ro" -e BASE_URL=http://app:8000 -e ADMIN_TOKEN=$token grafana/k6 run /load/coupon_rush.js
```

k6를 설치한 경우:

```powershell
k6 run -e BASE_URL=http://localhost:8000 -e ADMIN_TOKEN=$token load/coupon_rush.js
```

## 설정 (.env)

| 변수 | 설명 |
|---|---|
| `POSTGRES_USER` / `POSTGRES_PASSWORD` / `POSTGRES_DB` | DB 계정 |
| `POSTGRES_HOST` / `POSTGRES_PORT` | DB 주소 (compose에서는 `postgres:5432`) |
| `ADMIN_TOKEN` | 관리자 API 토큰 |
| `APP_PORT` | 호스트에 여는 포트 |
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` | worker당 커넥션 풀 (3 / 0, worker 4개라 최대 12) |
| `DB_POOL_TIMEOUT` | 커넥션 대기 한도(초). 줄이면 부하 시 503이 나타남 |
| `LOG_FILE` | 로그 파일 경로 |

postgres 포트는 호스트에 열지 않습니다. DB를 직접 보려면:

```powershell
docker compose exec postgres sh -c 'psql -U $POSTGRES_USER -d $POSTGRES_DB'
```

## 로그

요청마다 JSON 한 줄을 stdout과 `logs/app.log`에 남깁니다.

```json
{"time": "...", "level": "INFO", "pid": 10, "message": "request", "method": "POST", "path": "/api/events/1/issue", "status": 201, "duration_ms": 12.3}
```

## 구조 메모

- uvicorn worker 4개, 발급 API는 `def`(스레드풀 실행)라서 worker 안에서도 요청이 겹칩니다.
- 커넥션 풀이 작아 부하 시 요청이 줄을 섭니다. 위 테스트에서 응답 시간 평균은 약 3초였습니다.
  stats API도 같은 풀을 쓰므로 부하 중에는 함께 느려집니다.
- DB 세션은 엔드포인트 함수 안에서 열고 닫습니다. FastAPI `Depends`로 바꾸면 작은 풀과 스레드풀이
  서로를 기다려 요청이 타임아웃까지 멈춥니다. 이것은 시연용 버그가 아닙니다.
