# 배포, Zabbix, MCP

서버는 Ubuntu 1대(2 vCPU, 2GB 메모리 + 스왑 2GB)를 기준으로 합니다. 메모리가 빠듯해 컨테이너마다
제한을 걸었습니다(합계 2GB). `free -h`에서 Swap이 0이면 먼저 스왑을 만드세요. `SERVER_IP`, `SSH_USER`는 실제 값으로 바꾸세요.
비밀 값(키, 토큰, 비밀번호)은 채팅이나 git에 넣지 마세요.

## 0. 방화벽 (클라우드 콘솔의 보안 그룹)

| 포트 | 용도 | 허용 대상 |
|---|---|---|
| 22 | SSH, GitHub Actions 배포 | GitHub Actions의 IP는 고정돼 있지 않아 전체 허용이 필요합니다. 비밀번호 로그인은 끄세요. |
| 8000 | 쿠폰 앱, k6 | 내 IP |
| 8080 | Zabbix 웹 | 외부에 열지 않음. 필요하면 내 IP만 (아래 참고) |
| 8001 | MCP | 외부에 열지 않음 (SSH 터널) |
| 9100 | Watcher A2A | 외부에 열지 않음 (SSH 터널) |
| 8002 | 로그 조회 MCP | 외부에 열지 않음 (SSH 터널, 선택) |
| 10050, 10051 | Zabbix 내부 | 열지 않음 |

앱과 Zabbix 웹은 HTTP입니다. Docker가 여는 포트는 `ufw` 규칙을 우회할 수 있으니 클라우드 방화벽에서 막으세요.

### Zabbix 웹(8080)과 MCP(8001) 접속

두 포트는 전체 인터넷(`0.0.0.0/0`)에 열지 않습니다. 아래 둘 중 하나로 접속합니다.

**방법 A. SSH 터널 (권장).** 방화벽에서 8080, 8001을 열지 않고, 내 PC에서 터널을 엽니다.

```powershell
ssh -N -L 8080:127.0.0.1:8080 -L 8001:127.0.0.1:8001 -L 9100:127.0.0.1:9100 SSH_USER@SERVER_IP
```

(9100은 Agent를 쓸 때만 필요합니다: [demo-runbook.md](demo-runbook.md).) 터널을 켜 둔 동안 Zabbix 웹은 `http://localhost:8080`, MCP는 `http://localhost:8001/mcp`입니다.
내 PC에서 8080이나 8001을 이미 쓰고 있으면 `-L 18080:127.0.0.1:8080`처럼 앞 번호를 바꾸세요.

**방법 B. 방화벽에서 내 IP만 허용.** 보안 그룹의 8080 인바운드 소스를 `내_공인_IP/32`로 지정하면
`http://SERVER_IP:8080`으로 접속합니다. 공인 IP가 바뀌면 규칙도 고쳐야 하고, 비밀번호가 암호화 없이(HTTP) 전송됩니다.

MCP(8001)는 서버의 `127.0.0.1`에만 열려 있어 방법 B로는 접속할 수 없습니다. SSH 터널을 쓰세요.

## 1. 서버: Docker, git, python3

[Docker 공식 설치 문서](https://docs.docker.com/engine/install/ubuntu/)대로 Docker Engine과 compose 플러그인을 설치한 뒤:

```bash
sudo apt-get install -y git python3 openssl
sudo usermod -aG docker "$USER"   # 다시 로그인해야 적용됩니다
docker compose version
```

## 2. 서버: 저장소 clone (비공개 저장소이므로 deploy key)

> **순서:** deploy key 등록과 3번(Secrets)은 push 전에 할 수 있습니다. `git clone`과 4번은 코드를
> GitHub에 push한 **뒤에** 하세요. push 직후의 첫 배포 실행은 서버에 저장소와 `.env`가 없어 실패합니다.
> 4번까지 마친 뒤 Actions 화면에서 다시 실행하거나 5번을 직접 실행하면 됩니다.

```bash
ssh-keygen -t ed25519 -f ~/.ssh/github_deploy -N ""
cat ~/.ssh/github_deploy.pub
```

출력된 공개 키를 GitHub 저장소 → Settings → Deploy keys에 **읽기 전용**으로 등록합니다.

```bash
printf 'Host github.com\n  IdentityFile ~/.ssh/github_deploy\n  IdentitiesOnly yes\n' >> ~/.ssh/config
git clone git@github.com:yeonseo24coco/CouponRush.git ~/CouponRush
```

## 3. GitHub Actions용 SSH 키와 Secrets

내 PC(PowerShell)에서 배포 전용 키를 만듭니다. passphrase는 비워 둡니다(Enter 두 번).

```powershell
ssh-keygen -t ed25519 -f "$HOME\.ssh\couponrush_actions"
```

`couponrush_actions.pub` 내용을 서버의 `~/.ssh/authorized_keys`에 한 줄로 추가한 뒤,
GitHub 저장소 → Settings → Secrets and variables → Actions에 등록합니다.

| Secret | 값 |
|---|---|
| `SSH_PRIVATE_KEY` | `couponrush_actions` 파일 전체 |
| `SSH_HOST` | 서버 IP 또는 도메인 |
| `SSH_USER` | 서버 사용자 |
| `SSH_KNOWN_HOSTS` (선택) | `ssh-keyscan SERVER_IP` 출력. 없으면 배포 때마다 키를 새로 받아 믿습니다. |

## 4. 서버: 설정 파일

```bash
cd ~/CouponRush
cp .env.example .env
cp .env.zabbix.example .env.zabbix
chmod 600 .env .env.zabbix
sed -i "s/^POSTGRES_PASSWORD=$/POSTGRES_PASSWORD=$(openssl rand -hex 16)/; s/^ADMIN_TOKEN=$/ADMIN_TOKEN=$(openssl rand -hex 24)/" .env
sed -i "s/^ZBX_DB_PASSWORD=$/ZBX_DB_PASSWORD=$(openssl rand -hex 16)/; s/^PG_MONITOR_PASSWORD=$/PG_MONITOR_PASSWORD=$(openssl rand -hex 16)/" .env.zabbix
sed -i "s/^DOCKER_GID=.*/DOCKER_GID=$(stat -c %g /var/run/docker.sock)/" .env.zabbix
```

## 5. 서버: 실행

```bash
docker compose up -d --build
bash scripts/create_monitor_user.sh
docker compose --env-file .env --env-file .env.zabbix -f docker-compose.zabbix.yml up -d --build
docker compose --env-file .env --env-file .env.zabbix -f docker-compose.zabbix.yml logs -f zabbix-server
```

처음에는 Zabbix DB를 만드는 데 몇 분 걸립니다. 로그에 `server #0 started`가 보이면 Ctrl+C로 빠져나옵니다.

## 6. Zabbix 설정

1. **첫 로그인 후 바로 Admin 비밀번호를 바꿉니다.** 0번의 방법으로 Zabbix 웹에 접속해
   (터널이면 `http://localhost:8080`) 기본 계정 `Admin` / `zabbix`로 로그인한 뒤,
   왼쪽 메뉴 User settings → Profile → **Change password**에서 바꿉니다.
   기본 비밀번호는 공개돼 있으므로, 바꾸기 전에는 8080을 누구에게도 열지 마세요.
2. 설정 스크립트를 실행합니다. 사용자 이름과 새 비밀번호를 묻습니다.
   (`.env.zabbix`의 `ZABBIX_API_TOKEN`에 Super admin 토큰을 넣으면 묻지 않습니다.)

```bash
python3 scripts/zabbix_setup.py --create-mcp-token
docker compose --env-file .env --env-file .env.zabbix -f docker-compose.zabbix.yml up -d
```

스크립트가 만드는 것:

- 호스트 `coupon-server` (Linux by Zabbix agent, Docker by Zabbix agent 2)
- `coupon.stats`를 10초마다 한 번 받아 `coupon.issued_count` 등 5개 dependent item으로 분리
- `web.page.perf[...]` (health 응답 시간), `coupon.pg.connections`
- secret 매크로 `{$COUPON.ADMIN_TOKEN}`, `{$PG.PASSWORD}`
- MCP용 읽기 전용 사용자 `mcp-reader`와 토큰 (`.env.zabbix`의 `MCP_ZABBIX_TOKEN`)

| Trigger | 조건 | 심각도 |
|---|---|---|
| Coupon over-issued | `over_issued = 1` | High |
| Duplicate coupons issued | `duplicate_users > 0` | High |
| Issue API average response is slow | `avg_response_ms_1m > {$COUPON.AVG_MS.WARN}` (2000) | Warning |
| CPU 5m average is high | CPU 5분 평균 `>= {$CPU.AVG5M.WARN}` (90) | Warning |

`Zabbix server`라는 기본 호스트의 agent 경고는 이 구성과 무관하므로 그 호스트를 비활성화해도 됩니다.
컨테이너 안의 agent2라서 파일시스템, 네트워크 지표는 호스트 값이 아닙니다. CPU와 메모리는 호스트 값입니다.

## 7. MCP 연결 (내 PC)

MCP 서버는 서버의 `127.0.0.1:8001`에만 열려 있고 자체 인증이 없습니다. SSH 터널로 접속합니다.

```powershell
ssh -N -L 8001:127.0.0.1:8001 SSH_USER@SERVER_IP
```

터널을 켜 둔 채 다른 창에서:

```powershell
claude mcp add --transport http zabbix http://localhost:8001/mcp
```

| 도구 | 반환 |
|---|---|
| `get_active_problems()` | 해결되지 않은 Problem 최대 20개 |
| `get_item_history(item_key, minutes)` | min/max/avg와 최근 30개 (최대 24시간) |
| `get_coupon_stats()` | 쿠폰 지표 5개의 최신 값 |
| `get_host_summary()` | CPU, 메모리, DB 연결, health, 컨테이너, Problem 수 |

도구 호출 로그:

```bash
docker compose --env-file .env --env-file .env.zabbix -f docker-compose.zabbix.yml logs mcp-zabbix | grep '"tool"'
```

## 8. 확인 체크리스트

내 PC(PowerShell, `C:\CouponRush`)에서 실행합니다. 서버 `.env`의 `ADMIN_TOKEN`을 입력합니다.

```powershell
$base = "http://SERVER_IP:8000"
```

```powershell
$token = Read-Host "server ADMIN_TOKEN"
```

```powershell
function Reset-Coupon { Invoke-RestMethod -Method Post "$base/api/admin/reset/1" -Headers @{ 'X-Admin-Token' = $token } }
```

```powershell
function Invoke-K6($script) { docker run --rm -v "${PWD}/load:/load:ro" -e BASE_URL=$base -e ADMIN_TOKEN=$token grafana/k6 run --quiet "/load/$script" }
```

### 8-1. 수집 확인

- [ ] Zabbix → Monitoring → Latest data에서 `coupon-server`의 `coupon.*` 값이 10초마다 갱신된다
- [ ] 컨테이너 상태와 `PostgreSQL connections total`에 값이 있다
- [ ] 서버에서 `docker compose --env-file .env --env-file .env.zabbix -f docker-compose.zabbix.yml exec -T mcp-zabbix python - < scripts/mcp_check.py`가 도구 4개 모두 `ok`

### 8-2. 중복 발급

```powershell
Reset-Coupon; Invoke-K6 coupon_dup.js
```

- [ ] 30초 안에 `Duplicate coupons issued` (High)
- [ ] MCP `get_active_problems`, `get_coupon_stats`에 보인다

### 8-3. 초과 발급과 응답 지연

```powershell
Reset-Coupon; Invoke-K6 coupon_rush.js
```

- [ ] 30초 안에 `Coupon over-issued` (High)
- [ ] `Issue API average response is slow` (Warning). 서버가 빨라 평균이 2000ms 이하면 뜨지 않는 것이 정상입니다. 마지막 요청 1분 뒤 해제됩니다.
- [ ] MCP `get_item_history("coupon.avg_response_ms_1m", 10)`의 max가 올라갔다

### 8-4. CPU

```powershell
Invoke-K6 coupon_sustain.js
```

- [ ] 7분 부하 중 `get_item_history("system.cpu.util", 10)`로 CPU가 오르는 것을 본다
- [ ] 5분 평균이 90% 이상이면 `CPU 5m average is high` (Warning)
- [ ] 90%에 못 미치면: 호스트 매크로 `{$CPU.AVG5M.WARN}`을 낮춰 Trigger만 확인하고 **90으로 되돌린다**

부하 중 k6를 서버에서 돌리면 k6 자체가 CPU를 쓰므로 내 PC에서 실행하세요.

### 8-5. 정리

```powershell
Reset-Coupon
```

- [ ] 초과/중복 Problem이 해제된다

## 로컬에서 확인한 결과 (Windows, Docker Desktop, Zabbix 7.0.32)

| 확인 | 결과 |
|---|---|
| 중복 부하 | `duplicate_users` 5, Problem 발생 |
| 1000건 부하 | 994장 발급, 평균 2828ms, 초과 발급과 응답 지연 Problem 발생 |
| CPU | 임계값을 1로 낮춰 Trigger 동작만 확인. 90% 조건은 **확인하지 못함** |
| MCP | 도구 4개 정상, `Host` 헤더가 다르면 421, MCP 토큰의 쓰기 호출은 거부됨 |

**확인하지 못한 것:** 실제 Linux 서버에서의 동작(`DOCKER_GID`, 메모리 여유), GitHub Actions 배포, SSH 터널을 통한 MCP 접속.

## 9. main 브랜치 보호 (GitHub)

`main`에 push하면 서버에 바로 배포됩니다. 사람이 확인하지 않은 변경이 `main`에 들어가면 그대로 운영에 반영된다는 뜻입니다.
Fixer는 **코드가** `fixer/` 브랜치에만 push하도록 막고 있지만(`agents/fixer/git_ops.py`), Fixer는 내 PC의 git 로그인을 그대로 씁니다.
그 로그인은 `main`에도 쓸 수 있습니다. 그래서 GitHub가 같은 규칙을 한 번 더 강제하게 하는 것이 두 번째 방어선입니다.

### 먼저 확인: 내 저장소에서 쓸 수 있는가

GitHub 공식 문서([About protected branches](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches),
[About rulesets](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/about-rulesets))에 따르면 보호 브랜치와 룰셋은 이렇습니다.

| 저장소 | 사용 가능한 플랜 |
|---|---|
| 공개 | GitHub Free 포함 모든 플랜 |
| **비공개** | **GitHub Pro, Team, Enterprise** |

**이 저장소는 비공개이므로, GitHub Free 개인 계정이면 아래 규칙을 만들 수 없습니다.** 확인 방법: 저장소 Settings → Branches에서
"Add classic branch protection rule"을 누를 수 있고 저장되는지 보세요. 안 되면 맨 아래 "대안"으로 가세요.

### 설정 방법

1. 저장소 페이지 → **Settings** → 왼쪽 "Code, planning, and automation" → **Branches**
2. "Branch protection rules" 아래 **Add classic branch protection rule**
3. **Branch name pattern**에 `main`
4. 아래 항목을 고릅니다.

| 항목 | 설정 | 이유 |
|---|---|---|
| Require a pull request before merging | 켬 | `main`에 직접 push하지 못하고 PR로만 들어가게 함 |
| (그 아래) Require approvals | 혼자 쓰는 저장소면 **끔** | 켜면 보통 PR 작성자는 자기 PR을 승인할 수 없어 merge가 막힙니다 (GitHub의 일반적인 동작, 위 문서에서 직접 확인한 것은 아님). 여럿이 쓰면 1명으로 켜세요 |
| Do not allow bypassing the above settings | 켬 | 문서에 따르면 규칙은 기본적으로 관리자 권한이 있는 사람에게는 적용되지 않습니다. 저장소 주인인 내 계정이 우회하지 못하게 합니다 |
| Allow force pushes | **끔** (기본값) | 기록을 덮어쓰는 push 차단 |
| Allow deletions | **끔** (기본값) | `main` 삭제 차단 |
| Require status checks before merging | 지금은 고를 항목이 없음 | 시험(pytest)을 돌리는 workflow가 아직 없습니다. 만들면 그 이름을 골라 켜세요 |

5. **Create** (또는 Save changes)

### 설정 뒤 확인

- 내 PC에서 `main`에 직접 push해 보세요. 거부되어야 합니다 (거부 메시지의 정확한 문구는 확인하지 못했습니다).
- `fixer/` 브랜치를 push하고 GitHub에서 PR을 만들어 merge하는 것은 됩니다. 이것이 의도한 흐름입니다.
- merge하면 Actions의 `deploy`가 돌아 서버에 배포됩니다.

### 대안: 규칙을 만들 수 없을 때 (무료 + 비공개)

- **GitHub Pro로 올립니다.** 가장 간단합니다.
- 저장소를 공개로 바꾸는 것은 권하지 않습니다 (서버 구성과 운영 절차가 드러납니다).
- 절차로 막습니다. `.github/workflows/deploy.yml`에서 `on: push`를 빼고 `workflow_dispatch`(수동 실행)만 남기면,
  무엇이 `main`에 들어가도 내가 Actions에서 실행 버튼을 누르기 전에는 배포되지 않습니다. 대신 자동 배포는 포기합니다. **지금은 바꾸지 않았습니다.**
- 어느 경우든 지켜지는 것: Fixer의 코드가 `fixer/` 브랜치 외에는 push하지 않고(시험으로 확인), 강제 push를 하지 않으며,
  PR을 만들고 merge하는 것은 항상 사람이 합니다.
