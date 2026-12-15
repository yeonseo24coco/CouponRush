"""Fixer가 쓰는 git 작업. 셸을 거치지 않고, main으로는 절대 push하지 않는다."""

import os
import re
import subprocess
from pathlib import Path

BRANCH_PREFIX = "fixer/"
BRANCH_PATTERN = re.compile(r"^fixer/[a-z0-9][a-z0-9._-]{0,80}$")
ALLOWED_CHANGE_PREFIX = "app/"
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
    return [f for f in files if not f.startswith(ALLOWED_CHANGE_PREFIX)]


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
