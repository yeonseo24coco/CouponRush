"""Fixer가 쓰는 git 작업. 셸을 거치지 않고, main으로는 절대 push하지 않는다."""

import os
import re
import subprocess
from pathlib import Path

BRANCH_PREFIX = "fixer/"
BRANCH_PATTERN = re.compile(r"^fixer/[a-z0-9][a-z0-9._-]{0,80}$")
ALLOWED_CHANGE_PREFIX = "app/"
# 의존성과 배포 설정: 바꿀 수는 있지만 사람의 별도 승인이 필요하다 (tools.py의 APPROVAL_FILES와 같다)
APPROVAL_FILES = ("requirements.txt", "Dockerfile", "docker-compose.yml")
CONFIG_FILE = re.compile(r"^(requirements[^/]*\.txt|Dockerfile[^/]*|docker-compose[^/]*\.ya?ml)$")
DEFAULT_MAX_DIFF_LINES = 200
AUTHOR = ("Fixer Agent", "fixer-agent@localhost")


class GitError(RuntimeError):
    pass


def run_git(args: list[str], cwd: str | Path, timeout: int = 180) -> str:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env, encoding="utf-8")
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"git {' '.join(args[:2])} timed out") from exc
    if result.returncode != 0:
        raise GitError(f"git {' '.join(args[:2])} failed: {(result.stderr or result.stdout).strip()[:400]}")
    return result.stdout


def clone(repo_url: str, dest: str | Path, base_branch: str = "main") -> None:
    run_git(["clone", "--quiet", "--branch", base_branch, repo_url, str(dest)], cwd=".")


def check_branch_name(branch: str) -> str:
    if not BRANCH_PATTERN.match(branch):
        raise GitError(f"branch name must match {BRANCH_PATTERN.pattern}: {branch!r}")
    return branch


def create_branch(cwd: str | Path, branch: str) -> None:
    run_git(["checkout", "-b", check_branch_name(branch)], cwd)


def diff(cwd: str | Path) -> str:
    run_git(["add", "-A"], cwd)
    return run_git(["diff", "--cached", "--no-color"], cwd)


def changed_files(cwd: str | Path) -> list[str]:
    run_git(["add", "-A"], cwd)
    return [line for line in run_git(["diff", "--cached", "--name-only"], cwd).splitlines() if line]


def disallowed_changes(files: list[str]) -> list[str]:
    """바꿀 수 없는 파일. app/ 와 별도 승인 파일 외에는 모두 해당한다 (tests/ agents/ .github/ docs/ scripts/ .env* 포함)."""
    return [f for f in files if not (f.startswith(ALLOWED_CHANGE_PREFIX) or f in APPROVAL_FILES)]


def config_file_changes(files: list[str]) -> list[str]:
    """사람의 별도 승인이 필요한 변경: 의존성(requirements), Dockerfile, compose 파일."""
    return [f for f in files if "/" not in f and CONFIG_FILE.match(f)]


def changed_line_count(diff: str) -> int:
    """diff에서 실제로 바뀐 줄 수 (추가된 줄 + 지운 줄). 파일 머리글과 앞뒤 문맥은 세지 않는다."""
    return sum(1 for line in diff.splitlines() if line[:1] in "+-" and not line.startswith(("+++", "---")))


SYMLINK_MODE = re.compile(r"^(?:new file mode|deleted file mode|old mode|new mode) 120000\b", re.MULTILINE)


def diff_has_symlink(diff: str) -> bool:
    """diff가 심볼릭 링크(파일 모드 120000)를 만들거나 바꾸는가."""
    return bool(SYMLINK_MODE.search(diff))


def iter_added_lines(diff: str):
    """diff의 추가된 줄을 (파일, 줄 번호, 내용)으로 돌려준다."""
    file, number = "?", 0
    for line in diff.splitlines():
        if line.startswith("+++ "):
            file = line[4:].removeprefix("b/")
        elif line.startswith("@@"):
            match = re.search(r"\+(\d+)", line)
            number = int(match.group(1)) - 1 if match else 0
        elif line.startswith("+") and not line.startswith("+++"):
            number += 1
            yield file, number, line[1:]
        elif not line.startswith("-") and not line.startswith("\\"):
            number += 1


def commit(cwd: str | Path, message: str) -> str:
    name, email = AUTHOR
    run_git(["add", "-A"], cwd)
    run_git(["-c", f"user.name={name}", "-c", f"user.email={email}", "commit", "--quiet", "-m", message], cwd)
    return run_git(["rev-parse", "HEAD"], cwd).strip()


def push(cwd: str | Path, branch: str, remote: str = "origin") -> None:
    """fixer/ 브랜치만 올린다. 강제 push도, 다른 이름의 브랜치도 허용하지 않는다."""
    check_branch_name(branch)
    current = run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd).strip()
    if current != branch:
        raise GitError(f"checked out branch is {current!r}, expected {branch!r}")
    run_git(["push", "--set-upstream", remote, f"refs/heads/{branch}:refs/heads/{branch}"], cwd)


def compare_url(repo_url: str, base: str, branch: str) -> str:
    web = re.sub(r"\.git$", "", repo_url.strip())
    return f"{web}/compare/{base}...{branch}?expand=1"
