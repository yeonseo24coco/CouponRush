# Agent 설계 문서: 배포 Agent, 총괄 Agent (설계만, 구현하지 않음)

> **이 문서는 설계 과제입니다. 아래 두 Agent는 구현하지 않았습니다.**
> 이미 구현된 Agent는 Watcher(감시)와 Fixer(수정)입니다 ([demo-runbook.md](demo-runbook.md)).
> 현재는 사람이 하는 일(PR merge, 배포 확인, 재시험 지시, 전체 진행 관리)을 이 두 Agent가 맡는 구조를 설계합니다.

## 1. 전체 구조

```
                       ┌────────────── 총괄 Agent (Orchestrator) ──────────────┐
                       │  장애 하나당 상태 기계, 예산·시도 횟수, 사람에게 보고       │
                       └───┬────────────────┬─────────────────┬───────────────┘
              A2A 위임      │                │                 │
                  ┌────────▼───┐    ┌───────▼──────┐   ┌──────▼───────┐
                  │  Watcher   │    │    Fixer     │   │  배포 Agent    │
                  │ 감시·판정    │    │ 원인 분석·수정 │   │ merge·배포·점검 │
                  └─────┬──────┘    └──────┬───────┘   └──────┬───────┘
                   Zabbix MCP        저장소(app/)        GitHub·Actions
                   (읽기 전용)       fixer/* 브랜치       (서버에는 직접 접속 안 함)
```

| Agent | 상태 | 하는 일 | 하지 않는 일 |
|---|---|---|---|
| Watcher | **구현됨** | 감지, 증상 보고, 재시험 판정 | 원인 분석, 수정 |
| Fixer | **구현됨** | 코드를 읽고 원인 분석, 수정, 브랜치 push | main push, merge, 배포 |
| 배포 Agent | 설계 | PR 검증, (승인 후) merge, 배포 추적, 배포 후 점검, 롤백 | 코드 수정, 원인 분석 |
| 총괄 Agent | 설계 | 위임, 진행 관리, 한도 적용, 사람에게 보고 | 코드·서버·DB 직접 접근 |

**공통 원칙:** 각 Agent는 자기 역할의 도구만 가지며 (최소 권한), 서로의 일을 대신하지 않습니다.
모든 Agent는 기존 `guard.py`(최대 20턴, `[END]`, 유사도, 속도 제한, 토큰 예산, 타임아웃, STOP/KILL_SWITCH, 사람 승인)와
`a2a_log.py`(모든 메시지 기록, 비밀 가림)를 그대로 씁니다.

---

## 2. 배포 Agent (Deployer)

### 2.1 목적

Fixer가 올린 수정을 **안전하게 운영에 반영**하고, 반영된 결과가 정상인지 확인합니다.
지금은 사람이 PR을 보고 merge → Actions 확인 → 마이그레이션 확인(`scripts/db_schema.sh`)을 합니다.

### 2.2 입력과 출력

| 입력 (A2A 메시지) | 내용 |
|---|---|
| `deploy_request` | `incident_id`, `branch`, `pr_url`(또는 branch), Fixer의 `root_cause`·`change_summary`·`files` |
| `rollback_request` | `incident_id`, 되돌릴 대상 |

| 출력 (A2A 메시지) | 내용 |
|---|---|
| `deploy_plan` | 변경 요약, 위험도 평가(스키마 변경 여부, 영향 범위), 필요한 사람 승인 항목 |
| `deploy_result` | `status`(`deployed`/`failed`/`rolled_back`/`declined`), merge 커밋, Actions 실행 결과, 점검 결과 |

### 2.3 처리 순서

```
deploy_request 수신
  1. PR 정적 검사 (결정적 규칙, LLM 아님)
       - 변경 파일이 app/ 안인가, 금지 경로(.github/, scripts/, docker-compose*, .env*) 변경 없음
       - 비밀 값 패턴 없음, 커밋 작성자가 Fixer Agent
  2. 위험도 분석 (LLM 보조)
       - SQL 마이그레이션 파일이 있으면 "스키마 변경 있음"으로 표시, 되돌릴 방법 설명
  3. 사람 승인 요청  ──▶ 승인 없으면 중단 (declined)          ← 필수 승인 지점 ①
  4. (스키마 변경이 있으면) 사전 조건 점검: 발급 내역 초기화 여부 확인 요청   ← 필수 승인 지점 ②
  5. merge (GitHub API, squash)
  6. Actions 실행을 추적 (성공/실패/제한 시간)
  7. 배포 후 점검 (결정적 규칙)
       - /health 200, 앱 컨테이너 가동, schema_migrations에 새 파일 기록,
         `MIGRATION FAILED` 로그 없음, Zabbix에 새 Problem 없음
  8. 실패 시: revert 커밋을 PR로 만들고 사람 승인 후 같은 절차로 되돌림
  9. deploy_result 전송
```

### 2.4 권한 (허용 / 금지)

| 허용 | 금지 |
|---|---|
| 저장소 읽기, PR 조회, **PR merge**, revert PR 생성 (GitHub 토큰은 이 저장소 하나, `contents`·`pull requests`만) | 서버 SSH 접속, 서버 파일·DB 직접 변경 |
| Actions 실행 상태 조회 | 워크플로 파일, Secrets, 저장소 설정 변경 |
| 읽기 전용 점검 (공개 `/health`, Watcher 경유 Zabbix 지표) | `--force` push, 다른 브랜치 삭제, 코드 수정 |

배포 자체는 **기존 GitHub Actions가 합니다**(main push에 반응). 배포 Agent는 서버 열쇠를 갖지 않습니다.

### 2.5 추가 guard

- **배포 창:** 같은 저장소에서 10분에 1회까지만 merge.
- **merge는 항상 사람 승인 뒤에만** (자동 승인 옵션을 만들지 않음). 승인 없이 대기하면 `timeout`으로 `declined`.
- 같은 PR을 두 번 merge하지 않음 (merge 커밋 기록으로 확인).
- STOP 파일이 있으면 진행 중이던 작업은 **다음 단계로 넘어가지 않고** 멈춤 (이미 시작된 Actions는 취소하지 않음).

### 2.6 실패 처리

| 상황 | 동작 |
|---|---|
| PR 검사 실패 | `declined`, 이유를 Fixer와 총괄에게 전달 |
| Actions 실패 | `failed`, 로그 요약 보고. 자동 재시도 없음 |
| 마이그레이션 실패 (앱이 뜨지 않음) | 즉시 `failed` + 롤백 제안 (revert PR 준비, 사람 승인 대기) |
| 배포 후 점검 실패 | 롤백 제안, 총괄에게 `escalate` |
| GitHub API 오류 | 3회까지 간격을 두고 재시도, 이후 `failed` |

---

## 3. 총괄 Agent (Orchestrator)

### 3.1 목적

장애 하나를 **감지에서 해결 확인까지** 끌고 가는 단일 진입점입니다.
어느 Agent가 지금 무엇을 해야 하는지 정하고, 진행과 비용, 반복 횟수를 관리하며, 사람에게 보고합니다.
**코드, 서버, DB에는 직접 접근하지 않습니다.**

### 3.2 장애 상태 기계

```
DETECTED ──▶ ANALYZING ──▶ FIX_PROPOSED ──▶ AWAITING_DEPLOY_APPROVAL ──▶ DEPLOYING
   ▲             │              │                    │                      │
   │             ▼              ▼                    ▼                      ▼
   │         ESCALATED ◀── (시도 초과 / 예산 초과 / 사람 거절 / 점검 실패)    VERIFYING
   │                                                                        │
   └──────── REOPENED (재발) ◀──────────────── RESOLVED ◀──── resolved ─────┘
                                                              └─ still_failing → ANALYZING (시도 +1)
```

| 상태 | 담당 | 나가는 조건 |
|---|---|---|
| DETECTED | Watcher | `incident_report` 수신 |
| ANALYZING | Fixer | `fix_proposal` 수신 (또는 분석 실패) |
| FIX_PROPOSED / AWAITING_DEPLOY_APPROVAL | 사람 + 배포 Agent | `deploy_plan`에 대한 사람 승인 |
| DEPLOYING | 배포 Agent | `deploy_result` 수신 |
| VERIFYING | Watcher | `verify_result` 수신 (`resolved` / `still_failing` / `inconclusive`) |
| RESOLVED | 총괄 | 일정 시간(예: 10분) 재발 없음 |
| ESCALATED | 사람 | 사람이 직접 처리하거나 재개 지시 |

### 3.3 입력과 출력

| 방향 | 메시지 | 용도 |
|---|---|---|
| 총괄 → Fixer | `task_assign` | 장애 보고와 이전 시도의 판정 결과를 전달 |
| 총괄 → 배포 Agent | `deploy_request` | Fixer의 제안을 전달 |
| 총괄 → Watcher | `verify_request` | 배포 후 재시험 판정 요청 |
| 각 Agent → 총괄 | `status`, `escalate` | 진행 보고, 막혔다는 보고 |
| 총괄 → 사람 | 알림 | 승인 요청, 중단, 해결 보고 |

장애 기록은 `logs/incidents.jsonl`에 한 줄씩 남깁니다.

```json
{"incident_id": "inc-20261215-1", "state": "VERIFYING", "attempt": 1, "tokens": {"watcher": 12400, "fixer": 188000},
 "history": [{"state": "DETECTED", "at": "..."}], "owner_decisions": [{"what": "merge", "approved": true, "at": "..."}]}
```

### 3.4 총괄이 직접 적용하는 한도

| 규칙 | 기본값 | 위반 시 |
|---|---|---|
| 장애당 수정 시도 횟수 | 2 | ESCALATED |
| 장애당 전체 토큰 예산 (Agent 합계) | 1M | 모든 위임 중단, ESCALATED |
| 장애당 전체 시간 | 60분 | ESCALATED |
| 동시에 처리하는 장애 수 | 1 (나머지는 대기열) | 대기 |
| 같은 원인의 재발 | 2회까지 자동 재시도 | 이후 ESCALATED |

각 Agent의 `guard.py`는 그대로 대화 단위로 동작합니다. 총괄의 한도는 **Agent들을 가로지르는 합계**를 관리하는 한 단계 위의 방어선입니다.

### 3.5 권한 (허용 / 금지)

| 허용 | 금지 |
|---|---|
| 각 Agent에게 A2A 메시지 전송, 상태 조회 | 저장소 쓰기, merge, 서버·DB 접근 |
| 장애 기록 파일 쓰기, 사람에게 알림 | Zabbix 설정 변경, 사람 승인 대행 |
| 비상 정지 신호 전파 (STOP 파일 생성) | 다른 Agent의 한도·지침 변경 |

### 3.6 실패 처리

| 상황 | 동작 |
|---|---|
| Agent가 응답하지 않음 (timeout) | 한 번 재시도, 그다음 ESCALATED |
| 두 Agent가 서로 같은 말을 반복 | 각 guard의 `similar_message`로 중단 → 총괄이 ESCALATED로 전환 |
| Fixer가 수정을 못 만듦 | 시도 횟수를 센 뒤 재위임 또는 ESCALATED |
| 판정이 `inconclusive` | 사람에게 "재시험 부하가 충분한지" 확인 요청 (자동 재판정 반복 금지) |
| 총괄 자신이 중단됨 | 진행 중인 Agent들은 현재 단계만 끝내고 다음 위임을 받지 않음 |

---

## 4. 시퀀스 (정상 경로)

```
Watcher        총괄          Fixer         배포 Agent       사람
  │ incident_report │            │              │            │
  ├────────────────▶│            │              │            │
  │                 │ task_assign│              │            │
  │                 ├───────────▶│ (코드 분석·수정)           │
  │                 │ fix_proposal              │            │
  │                 │◀───────────┤              │            │
  │                 │ deploy_request            │            │
  │                 ├──────────────────────────▶│ (검사·위험도)│
  │                 │                           │ 승인 요청 ──▶│ 승인
  │                 │                           │◀────────────┤
  │                 │                           │ merge → Actions → 점검
  │                 │ deploy_result             │            │
  │                 │◀──────────────────────────┤            │
  │ verify_request  │            │              │            │
  │◀────────────────┤            │              │            │
  │ verify_result   │            │              │            │
  ├────────────────▶│ RESOLVED → 사람에게 보고 ──────────────────▶│
```

## 5. 최소 권한 한눈에 보기

| 자원 | Watcher | Fixer | 배포 Agent | 총괄 Agent | 사람 |
|---|---|---|---|---|---|
| Zabbix (읽기) | ✔ (MCP) | ✘ | 간접(Watcher 경유) | 간접(Watcher 경유) | ✔ |
| 저장소 읽기 | ✘ | ✔ (`app/` 등) | ✔ | ✘ | ✔ |
| `fixer/*` 브랜치 push | ✘ | ✔ (사람 승인) | ✘ | ✘ | ✔ |
| main merge | ✘ | ✘ | ✔ (**사람 승인 뒤에만**) | ✘ | ✔ |
| 서버 SSH, DB | ✘ | ✘ | ✘ | ✘ | ✔ |
| LLM API 키 | ✔ | ✔ | ✔ | ✔ | — |

LLM 키는 Agent마다 별도 키를 발급해 각각 월 한도를 거는 것을 권장합니다.

## 6. 위험과 한계

- **승인 피로:** 승인 지점이 많으면 사람이 습관적으로 `y`를 누를 수 있습니다. 승인 화면에 변경 요약과 위험도를 함께 보여 줘서 무엇을 승인하는지 알 수 있게 합니다.
- **지표 지연:** Zabbix 수집 주기(10초)와 Problem 안정 시간(45초) 때문에 감지와 판정에 지연이 있습니다.
- **LLM 판단 오류:** 판정과 점검은 지표와 결정적 규칙으로 하고, LLM은 요약과 설명에만 씁니다.
- **단일 장애점:** 총괄이 멈추면 자동 진행이 멈춥니다. 각 Agent는 단독으로도 안전한 상태에서 멈추도록(진행 중이던 단계만 마침) 설계했습니다.
- **미구현:** 이 설계의 메시지 형식, 승인 UI, 알림 채널, 장애 대기열은 구현하지 않았고 세부 사항은 구현 단계에서 정합니다.

---

## 7. 협업 평가 기준

여러 Agent가 협업했을 때 **잘 했는가**를 숫자로 비교하기 위한 기준입니다. 모든 값은 로그(`logs/a2a.jsonl`)에서 계산하고,
`scripts/a2a_log_to_md.py`가 대화록 맨 위의 "협업 요약"에 자동으로 넣습니다. **구현된 Watcher와 Fixer 기준**이며,
배포 Agent와 총괄 Agent를 구현하면 같은 방식으로 이어서 잰다는 전제의 설계입니다.

### 7.1 지표

| 지표 | 정의 | 로그에서 얻는 법 | 왜 보나 |
|---|---|---|---|
| **감지→진단 시간** | Zabbix Problem이 시작된 시각부터, Fixer가 원인을 담은 `fix_proposal`을 보낸 시각까지 | 시작 시각은 보고서(`incident_report`)의 `active_problems[].since` (Zabbix가 기록한 시각). 없으면 Watcher의 `incident opened` 이벤트 시각 | 장애를 알고 원인을 찾기까지 걸린 시간. 구간별(감지→보고, 보고→진단)로도 보여 줍니다 |
| **턴 수** | 대화에서 오간 메시지 수 (보낸 것과 받은 것을 모두 셈, 폴링과 무시한 인사는 제외) | `direction`이 있는 메시지 중 `kind`가 폴링이 아닌 것 | 적을수록 군더더기 없이 협업했다는 뜻이고, 20에 가까우면 guard 한계에 닿았다는 신호 |
| **토큰** | Agent와 모델별 입력, 출력, 호출 수의 합 | `event: llm_usage` | 비용과 효율. 예산(Watcher 300k, Fixer 500k) 대비 사용률 |
| **guard 발동 횟수** | 이유별 횟수. 정상 종료(`[END]`)와 비정상 중단을 나눠서 셈 | `event: guard`의 `action`, `reason` | 폭주 방지 장치가 실제로 일했는지, 시연이 정상 경로였는지 |
| **진단 정확도** | Fixer의 `root_cause`가 의도한 결함의 원인과 얼마나 맞는지 | 아래 채점표 | 코드를 읽고 스스로 원인을 찾았는지 |

보조 지표: 수정 시도 횟수, 최종 판정(`resolved`/`still_failing`/`inconclusive`), Fixer가 Watcher에게 한 질문 수.

### 7.2 진단 정확도 채점표

기준은 [intended-bug.md](intended-bug.md)의 원인 표입니다. **원인마다 0~2점**이고, 원인이 두 개라서 만점은 4점입니다.

| 점수 | 기준 |
|---|---|
| 2 | 원인의 **작동 방식**(어떤 값을 읽고, 무엇이 끼어들고, 어떻게 어긋나는지)과 **위치**(파일, 함수, 변수)를 모두 짚음 |
| 1 | 위치나 증상은 짚었지만 방식이 불완전하거나 빠짐 |
| 0 | 둘 다 빗나감 (예: 커넥션 풀이나 서버 사양 탓으로 판단) |

- **예비 점수(자동):** [diagnosis-rubric.json](diagnosis-rubric.json)에 원인별 키워드 묶음을 두고, `root_cause` 텍스트에 각 묶음의 키워드가 나오는지로 0, 1, 2를 매깁니다.
  **키워드 대조이므로 표현이 다르면 놓칠 수 있고, 키워드만 나열해도 점수가 오를 수 있습니다.** 그래서 대화록에는 "예비 점수"라고 표시하고 진단 원문을 함께 싣습니다.
- **최종 점수(사람):** 원문을 읽고 위 기준표로 정합니다.
- **공정성:** 이 파일은 정답 정보를 담고 있어서 `docs/`에 두어 Fixer가 읽지 못하게 했고, Agent 지침에는 넣지 않았습니다. 평가에만 씁니다.
- 첫 진단과 가장 높은 진단을 따로 봅니다. 재시도에서 좋아졌다면, 판정 결과를 받아 스스로 고쳤다는 뜻입니다.

### 7.3 해석 기준 (초안)

처음 몇 번 돌려 보고 조정하세요. 숫자는 환경(서버 사양, 모델, 부하)에 따라 크게 달라집니다.

| 지표 | 좋음 | 보통 | 개선 필요 |
|---|---|---|---|
| 감지→진단 | 5분 이내 | 15분 이내 | 15분 초과 |
| 턴 수 (대화 하나) | 10 이하 | 20 이하 | guard 한계(20)에 닿음 |
| 토큰 (장애 하나) | 예산의 40% 이하 | 예산 이하 | 예산 초과로 중단 |
| 비정상 중단 | 0 | 1 | 2 이상 |
| 진단 정확도 | 4/4 | 2~3 | 1 이하 |

사람의 승인 대기 시간이 감지→진단 시간에 섞이지 않도록, 사람이 개입한 구간(push 승인, 재시험 준비)은 `fix_proposal` 이후라서 이 지표에 들어가지 않습니다.
다만 5턴 주인 확인이 분석 중에 나오면 그 대기 시간은 포함됩니다. 이 경우 확인한 시각을 메모해 두세요.

### 7.4 비교 실험 방법

1. **같은 시나리오를 3회 이상** 반복합니다 (reset, 같은 부하, 같은 모델). 평균과 최악값을 같이 봅니다.
2. **한 번에 하나만** 바꿔서 비교합니다.

| 바꾸는 것 | 방법 | 알 수 있는 것 |
|---|---|---|
| 로그 도구 유무 | 서버 `.env.agents`의 `WATCHER_LOGS_MCP_URL`을 비움 | 로그 근거가 진단 시간과 정확도에 주는 영향 |
| Fixer 모델 | `FIXER_LLM_MODEL` | 모델 성능 대비 토큰, 비용 |
| `ask_watcher` 사용 | Fixer(PC)의 `.env.agents`에서 `FIXER_MAX_QUESTIONS=0` (기본 3) | Watcher와의 협업이 진단에 도움이 되는지 (질문 수와 정확도를 함께 봄) |

3. 매 회 대화록을 만들어 "협업 요약"을 모으면 비교표가 됩니다.

```powershell
.venv\Scripts\python scripts\a2a_log_to_md.py logs\a2a.jsonl logs\a2a-watcher.jsonl -o run1.md
```

### 7.5 한계

- 진단 정확도의 자동 점수는 **참고용**입니다. 최종은 사람이 합니다.
- 반복 횟수가 적으면 우연의 영향이 큽니다. LLM 응답은 매번 다릅니다.
- 시간 지표는 Zabbix 수집 주기(10초)와 Problem 안정 시간(45초)이 하한을 정합니다. 감지 시각은 Zabbix 기록을 우선 쓰지만, 두 서버의 시계가 크게 어긋나 있으면 구간이 틀어질 수 있습니다.
- 토큰은 호출 응답에 담긴 사용량의 합이라, 제공사가 사용량을 돌려주지 않으면 0으로 잡힙니다.
- 이 기준은 현재 두 Agent(Watcher, Fixer)의 로그만으로 잽니다. 배포 Agent와 총괄 Agent의 로그가 생기면 같은 항목에 단계가 추가됩니다
  (예: 진단→배포 완료 시간, 총괄이 적용한 한도 발동 횟수).
