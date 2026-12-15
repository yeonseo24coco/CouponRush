"""저장소에 올라갈 파일에 로컬 비밀 값이 섞여 들어가지 않았는지 검사한다.

로컬 `.env`, `.env.zabbix`, `.env.agents`가 있을 때만 의미가 있다 (없으면 건너뛴다).
시험을 쓰다가 로컬 토큰을 예시로 그대로 붙여 넣는 실수를 막기 위한 것이다.
"""

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SENSITIVE = re.compile(r"(PASSWORD|TOKEN|SECRET|API_KEY|_KEY)$")
ENV_FILES = [".env", ".env.zabbix", ".env.agents"]


def local_secrets() -> dict[str, str]:
    secrets = {}
    for name in ENV_FILES:
        path = ROOT / name
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" not in line or line.lstrip().startswith("#"):
                continue
            key, value = (part.strip().strip('"').strip("'") for part in line.split("=", 1))
            if SENSITIVE.search(key) and len(value) >= 16:  # 짧은 값(포트, 이름)은 비밀이 아니다
                secrets[f"{name}:{key}"] = value
    return secrets


def committable_files() -> list[Path]:
    try:
        result = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"], cwd=ROOT,
                                capture_output=True, text=True, encoding="utf-8", check=True)
    except (OSError, subprocess.CalledProcessError):
        return []
    return [ROOT / line for line in result.stdout.splitlines() if line]


def test_no_local_secret_value_appears_in_a_committable_file():
    secrets = local_secrets()
    files = committable_files()
    if not secrets or not files:
        pytest.skip("no local .env files or not a git checkout")
    leaks = []
    for file in files:
        try:
            text = file.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        leaks += [f"{file.relative_to(ROOT).as_posix()} contains the value of {label}" for label, value in secrets.items() if value in text]
    assert not leaks, "\n".join(leaks)


def test_env_files_with_real_values_are_not_committable():
    files = {f.relative_to(ROOT).as_posix() for f in committable_files()}
    if not files:
        pytest.skip("not a git checkout")
    assert not {name for name in ENV_FILES if name in files}, "실제 값이 든 .env 파일은 git이 무시해야 한다"
    assert {".env.example", ".env.zabbix.example", ".env.agents.example"} <= files
