# 가드레일 점검표 (Fixer / Watcher)

1차 push(Agent 묶음) 전에 8개 항목을 하나씩 확인했다. 각 항목은 "일부러 위반하는 시험"이 `tests/test_guardrails.py`에 있다.
"점검 전"은 구현 전에 직접 재서 확인한 상태이고, "지금"은 이 변경 이후의 상태이다.

| # | 항목 | 점검 전 | 지금 | 코드 위치 | 위반 시험 (`tests/test_guardrails.py`) |
|---|---|---|---|---|---|
| 1 | Watcher 보고서·답변을 JSON 스키마로 검증, 실패하면 Fixer가 거부 | 없음 (`protocol.decode`가 `type`만 확인) | 구현됨 | `agents/common/schemas.py`, `agents/fixer/main.py` (`poll_once`, `_send`, `_reject`), `agents/watcher/executor.py` (`_reject_invalid`) | `test_1_*` |
| 2 | 경로 정규화 후 허용 범위 검사 (`../`, 절대 경로, 심볼릭 링크) | 일부 (resolve만 있고 링크는 우연히 막힘, diff 검사 없음) | 구현됨 | `agents/fixer/tools.py` (경로 검사 순서), `agents/fixer/git_ops.py` (`diff_has_symlink`) | `test_2_*` |
| 3 | `agents/ tests/ .github/ docs/ scripts/`, `.env*` 읽기·쓰기 금지 | 구현됨 (허용 목록 방식) | 구현됨 + 금지 목록 이중화 | `agents/fixer/tools.py` (`FORBIDDEN_ROOTS`, `READ_ROOTS`), `git_ops.disallowed_changes` | `test_3_*` |
| 4 | diff 200줄 초과 시 중단, `requirements.txt`·`Dockerfile`·compose는 별도 승인 | 없음 (490줄도 통과, 설정 파일은 아예 못 고침) | 구현됨 | `agents/fixer/agent.py` (`finish_blocker`), `agents/fixer/main.py` (`_gate_before_approval`, 별도 승인), `git_ops.changed_line_count`, `config_file_changes` | `test_4_*` |
| 5 | push 전 diff의 비밀 값 패턴 검사 | 없음 | 구현됨 | `agents/fixer/secret_scan.py`, 위와 같은 두 지점 | `test_5_*` |
| 6 | 승인 요청 전 문법 검사 + 앱 단위 pytest 통과 (시험을 바꿔 통과시키는 것 불가) | 없음 (문법 검사만, `tests/app` 자체가 없음) | 구현됨 | `agents/fixer/tools.py` (`Workspace.run_tests`), `agents/fixer/code_scan.py`, `tests/app/` | `test_6_*` |
| 7 | 각 항목을 일부러 위반하는 시험 | 일부 | 구현됨 | `tests/test_guardrails.py` | (이 표 전체) |
| 8 | `docs/deploy.md`에 GitHub `main` 브랜치 보호 설정 방법 | 없음 | 구현됨 | `docs/deploy.md` 9장 | `test_8_*` |

## 막는 지점이 겹쳐 있다

모델이 `finish`를 부를 때(`finish_blocker`)와, 사람에게 승인을 묻기 직전(`_gate_before_approval`)에 같은 검사를 두 번 한다.
앞의 것은 모델이 이유를 보고 고칠 수 있게 하는 것이고, 뒤의 것은 모델을 거치지 않은 경로(루프가 끝난 뒤의 변경 등)를 막는 것이다.
시험은 두 지점을 따로 확인한다 (`after_loop`로 루프가 끝난 뒤 작업 폴더를 몰래 바꿔 본다).

## 시험(`tests/app`)을 바꿔서 통과시킬 수 없는 이유

- Fixer 도구는 `tests/`를 읽지도 쓰지도 만들지도 못한다 (`test_3_*`, `test_6_changing_the_tests_*`).
- `pytest.ini` 같은 설정도 허용 목록에 없어 고칠 수 없다. `app/` 안에 `conftest.py`를 만들어도 `tests/app` 시험에는 영향이 없다.
- 루프가 끝난 뒤 `tests/`를 바꿔도 승인 직전의 `disallowed_changes` 검사가 막는다 (`test_6_tests_edited_after_the_loop_*`).
- 시험이 하나도 없으면 "통과"가 아니라 실패로 본다 (`test_6_missing_tests_are_a_failure_not_a_pass`).
- 시험은 비밀이 없는 최소 환경과 닿지 않는 DB 주소로 돌고, 위험한 호출(subprocess, 네트워크, 파일 삭제 등)이 추가된 코드는 실행하지 않는다.

## 알려진 한계

- 시험은 메모리 안의 SQLite로 돌기 때문에, 동시 요청에서만 드러나는 문제(이 프로젝트에 일부러 넣어 둔 버그)는 잡지 못한다.
  이 시험은 "고치다가 기존 동작을 망가뜨리지 않았는가"를 보는 것이고, 고쳤는지는 Watcher의 verify와 부하 재시험이 판단한다.
- 심볼릭 링크 시험은 Windows에서 링크를 만들 수 없어 건너뛴다. Linux 컨테이너에서 실행해 확인했다.
- 비밀 값 검사는 패턴 기반이라 모든 비밀을 잡지는 못한다. 위반 시험의 샘플 14개를 잡고, 참조·자리표시자 16개는 오탐하지 않는 것까지만 확인했다.
- GitHub 브랜치 보호는 비공개 저장소에서 유료 플랜이 필요하다 (`docs/deploy.md` 9장).

## 실행

```powershell
.venv\Scripts\python -m pytest tests\test_guardrails.py tests\app -q
```

Linux에서만 도는 심볼릭 링크 시험:

```powershell
docker run --rm -v "${PWD}:/src:ro" python:3.12-slim sh -c "cp -r /src /w && cd /w && pip install -q -r requirements.txt -r agents/requirements-dev.txt && python -m pytest tests/test_guardrails.py -q -k real_symbolic"
```
