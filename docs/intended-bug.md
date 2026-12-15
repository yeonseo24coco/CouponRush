# 시연용 결함 설명 (발표 자료)

> **Fixer(개발 Agent)의 접근 범위 밖입니다.** Fixer는 `app/`, `requirements.txt`, `Dockerfile`,
> compose 파일만 읽습니다. 이 문서의 내용을 Agent 지침이나 프롬프트에 넣지 마세요.

## ⚠️ 이 코드는 일부러 동시성 버그가 있습니다

나중에 개발 Agent가 버그를 찾아 고치는 시연을 위해 **의도적으로 허술하게** 만들었습니다.
실제 서비스에 쓰지 마세요. 시연 전에는 고치지 마세요.

`app/routers/events.py`의 `issue_coupon`은 "조회 → 파이썬에서 확인/계산 → 저장" 순서로 동작하고,
락, `SELECT ... FOR UPDATE`, 원자적 `UPDATE`, Redis, 유니크 제약이 하나도 없습니다.

| 버그 | 원인 | 확인 방법 |
|---|---|---|
| 초과 발급 | 여러 요청이 같은 `remaining_quantity`를 읽고 각자 1을 빼서 덮어씀 | stats의 `over_issued`, `issued_count` |
| 중복 발급 | "이미 받았는지" 확인과 저장 사이에 다른 요청이 끼어듦 | stats의 `duplicate_users` |

100장 이벤트에 k6로 1000건을 보낸 결과(로컬 PC, 5회): **833 ~ 997장 발급**.
같은 `user_id`로 50건을 동시에 보냈을 때는 12건이 발급됐습니다. 수치는 PC와 실행마다 달라집니다.
서버(2 vCPU, 2GB)에서는 1000건에 848장이 발급됐습니다.

## 시연 전에 확인할 것

- 코드의 원인 설명 주석은 시연 공정성을 위해 지웠습니다. 원인 설명은 이 문서에만 있습니다.
- 수정 후 재시험 절차는 [demo-runbook.md](demo-runbook.md)를 따릅니다.
