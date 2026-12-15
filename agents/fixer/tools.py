"""Fixer가 쓰는 도구. 작업 폴더 밖으로 나갈 수 없고, 읽기와 쓰기 범위가 정해져 있다.

임의 셸, 네트워크, git push는 여기에 없다. push는 사람이 승인한 뒤에 main.py가 한다.

경로 검사 순서 (하나라도 걸리면 거부):
  1. 절대 경로, 드라이브 문자, '..' 가 들어간 경로
  2. 경로의 어느 부분이든 심볼릭 링크
  3. 정규화한 뒤 작업 폴더 밖
  4. 금지 목록 (agents/ tests/ .github/ docs/ scripts/ .git, .env*)  <- 허용 목록과 별개로 한 번 더
  5. 허용 목록 (읽기: app/ 와 설정 파일 몇 개, 쓰기: app/ 와 별도 승인이 필요한 설정 파일)
"""

import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agents.fixer import code_scan, git_ops

READ_ROOTS = ("app", "requirements.txt", "Dockerfile", "docker-compose.yml")
WRITE_ROOT = "app"
# 쓸 수는 있지만 의존성이나 배포 설정을 바꾸므로 사람의 별도 승인이 필요한 파일 (main.py가 push 전에 묻는다)
APPROVAL_FILES = git_ops.APPROVAL_FILES
# 읽기도 쓰기도 금지. 허용 목록에 없으니 어차피 막히지만, 목록이 잘못 바뀌어도 이 폴더만은 열리지 않게 한 번 더 막는다.
FORBIDDEN_ROOTS = ("agents", "tests", ".github", "docs", "scripts", ".git")
BLOCKED_PARTS = {"__pycache__", ".venv", "node_modules"}
TEST_PATH = "tests/app"

MAX_FILE_BYTES = 200_000
MAX_READ_LINES = 400
MAX_SEARCH_HITS = 40
MAX_OUTPUT_CHARS = 12_000
MAX_TEST_OUTPUT_CHARS = 3_500
SAFE_ENV = {"PATH", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "LANG", "LC_ALL", "PATHEXT", "COMSPEC"}

TOOL_SPECS = [
    {"type": "function", "function": {
        "name": "list_files", "description": "읽을 수 있는 파일 목록. path가 '.'이면 최상위 항목, 폴더면 그 안의 파일(하위 폴더 포함).",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}},
    {"type": "function", "function": {
        "name": "read_file", "description": "파일을 줄 번호와 함께 읽는다 (한 번에 최대 400줄).",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}, "start_line": {"type": "integer"}, "end_line": {"type": "integer"}},
            "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "search", "description": "정규식으로 코드를 찾는다. 결과는 파일:줄: 내용.",
        "parameters": {"type": "object", "properties": {"pattern": {"type": "string"}, "path": {"type": "string"}},
                       "required": ["pattern"]}}},
    {"type": "function", "function": {
        "name": "replace_in_file",
        "description": "파일에서 old 문자열을 new로 바꾼다. old는 파일에 정확히 한 번만 나와야 한다. app/ 안의 파일을 고칠 수 있다. "
                       "requirements.txt, Dockerfile, docker-compose.yml도 고칠 수 있지만 사람의 별도 승인이 필요하다.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}, "old": {"type": "string"}, "new": {"type": "string"}},
            "required": ["path", "old", "new"]}}},
    {"type": "function", "function": {
        "name": "create_file", "description": "app/ 안에 새 파일을 만든다. 이미 있으면 실패한다.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                       "required": ["path", "content"]}}},
    {"type": "function", "function": {
        "name": "show_diff", "description": "지금까지 바꾼 내용을 diff로 본다.", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "run_checks", "description": "app/ 의 파이썬 문법을 검사한다.", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "run_tests", "description": "앱 단위 테스트를 돌린다. 테스트 파일은 읽거나 고칠 수 없다. finish는 이 테스트를 통과해야 받아들여진다.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "ask_watcher", "description": "Watcher(감시 Agent)에게 로그나 지표의 사실을 묻는다 (시도당 최대 3번). "
        "답에는 Watcher가 조회한 로그 근거가 붙는다. 원인이나 해결 방법은 알려 주지 않는다.",
        "parameters": {"type": "object", "properties": {"question": {"type": "string"}}, "required": ["question"]}}},
    {"type": "function", "function": {
        "name": "finish", "description": "수정을 마친다. 원인과 변경 내용을 적는다. 변경이 너무 크거나 테스트가 실패하면 받아들여지지 않는다.",
        "parameters": {"type": "object", "properties": {
            "root_cause": {"type": "string"}, "change_summary": {"type": "string"}},
            "required": ["root_cause", "change_summary"]}}},
]


class ToolError(Exception):
    """모델에게 그대로 돌려줄 오류 메시지."""


@dataclass
class TestResult:
    __test__ = False  # pytest가 시험 클래스로 오해하지 않게 한다

    passed: bool
    ran: bool
    output: str


class Workspace:
    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()

    # ---- 경로 검사 ------------------------------------------------------------

    def _rel(self, path: str, *, write: bool = False) -> Path:
        if not isinstance(path, str) or not path.strip():
            raise ToolError("path is required")
        normalized = path.replace("\\", "/").strip()
        if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
            raise ToolError("absolute paths are not allowed")
        parts = [p for p in normalized.split("/") if p not in ("", ".")]
        if ".." in parts:
            raise ToolError("'..' is not allowed in paths")
        if not parts:
            raise ToolError("path is the workspace root")

        # 심볼릭 링크는 경로의 어느 부분이든 허용하지 않는다 (밖을 가리키든 안을 가리키든).
        current = self.root
        for part in parts:
            current = current / part
            if current.is_symlink():
                raise ToolError(f"symbolic links are not allowed: {'/'.join(parts)}")

        target = current.resolve()
        try:
            rel = target.relative_to(self.root)
        except ValueError:
            raise ToolError("path is outside the workspace") from None
        rel_parts = rel.parts
        if not rel_parts:
            raise ToolError("path is the workspace root")

        if rel_parts[0] in FORBIDDEN_ROOTS:
            raise ToolError(f"not accessible: {rel.as_posix()} ({rel_parts[0]}/ is off limits)")
        if BLOCKED_PARTS & set(rel_parts) or any(p.startswith(".env") for p in rel_parts):
            raise ToolError(f"path is not accessible: {rel.as_posix()}")

        if write:
            in_app = rel_parts[0] == WRITE_ROOT and len(rel_parts) >= 2
            if not in_app and rel.as_posix() not in APPROVAL_FILES:
                raise ToolError(f"you can only write inside {WRITE_ROOT}/ (or {', '.join(APPROVAL_FILES)}, which need separate approval)")
        elif rel_parts[0] not in READ_ROOTS:
            raise ToolError(f"not accessible: {rel.as_posix()} (readable: {', '.join(READ_ROOTS)})")
        return rel

    def _file(self, path: str, *, write: bool = False) -> Path:
        rel = self._rel(path, write=write)
        return self.root / rel

    def _readable_files(self, base: Path) -> list[Path]:
        """base 아래의 읽을 수 있는 파일. 심볼릭 링크는 따라가지도, 목록에 넣지도 않는다."""
        if base.is_file():
            return [base]
        found = []
        for directory, dirnames, filenames in os.walk(base, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if d not in BLOCKED_PARTS and not d.startswith(".env") and not (Path(directory) / d).is_symlink())
            for name in sorted(filenames):
                path = Path(directory) / name
                if path.is_symlink() or name.startswith(".env") or path.stat().st_size > MAX_FILE_BYTES:
                    continue
                found.append(path)
        return found

    # ---- 도구 -----------------------------------------------------------------

    def list_files(self, path: str = ".") -> str:
        if path in (".", "", "./"):
            entries = [f"{name}/" if (self.root / name).is_dir() else name for name in READ_ROOTS
                       if (self.root / name).exists() and not (self.root / name).is_symlink()]
            return "\n".join(entries)
        base = self._file(path)
        if not base.exists():
            raise ToolError(f"no such path: {path}")
        files = self._readable_files(base)
        return "\n".join(f"{p.relative_to(self.root).as_posix()}  ({p.stat().st_size} bytes)" for p in files[:200]) or "(empty)"

    def read_file(self, path: str, start_line: int = 1, end_line: int | None = None) -> str:
        file = self._file(path)
        if not file.is_file():
            raise ToolError(f"not a file: {path}")
        if file.stat().st_size > MAX_FILE_BYTES:
            raise ToolError("file is too large")
        lines = file.read_text(encoding="utf-8", errors="replace").splitlines()
        start = max(1, int(start_line or 1))
        end = min(len(lines), int(end_line) if end_line else start + MAX_READ_LINES - 1, start + MAX_READ_LINES - 1)
        body = "\n".join(f"{n:>4}  {lines[n - 1]}" for n in range(start, end + 1))
        suffix = f"\n[showing lines {start}-{end} of {len(lines)}]" if end < len(lines) or start > 1 else ""
        return (body + suffix)[:MAX_OUTPUT_CHARS]

    def search(self, pattern: str, path: str = "app") -> str:
        try:
            regex = re.compile(pattern)
        except re.error as exc:
            raise ToolError(f"invalid regex: {exc}") from None
        base = self._file(path)
        if not base.exists():
            raise ToolError(f"no such path: {path}")
        hits = []
        for file in self._readable_files(base):
            try:
                text = file.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            for number, line in enumerate(text.splitlines(), 1):
                if regex.search(line):
                    hits.append(f"{file.relative_to(self.root).as_posix()}:{number}: {line.strip()[:200]}")
                    if len(hits) >= MAX_SEARCH_HITS:
                        return "\n".join(hits) + "\n[more results omitted]"
        return "\n".join(hits) or "(no matches)"

    def replace_in_file(self, path: str, old: str, new: str) -> str:
        file = self._file(path, write=True)
        if not file.is_file():
            raise ToolError(f"not a file: {path}")
        if not old:
            raise ToolError("old must not be empty")
        text = file.read_text(encoding="utf-8")
        count = text.count(old)
        if count != 1:
            raise ToolError(f"old must appear exactly once, but appears {count} times")
        updated = text.replace(old, new)
        if len(updated.encode("utf-8")) > MAX_FILE_BYTES:
            raise ToolError("file would become too large")
        file.write_text(updated, encoding="utf-8", newline="\n")
        return f"updated {path}"

    def create_file(self, path: str, content: str) -> str:
        file = self._file(path, write=True)
        if file.exists():
            raise ToolError(f"already exists: {path} (use replace_in_file)")
        if len(content.encode("utf-8")) > MAX_FILE_BYTES:
            raise ToolError("content is too large")
        if file.relative_to(self.root).as_posix() in APPROVAL_FILES:
            raise ToolError(f"{path} cannot be created here")
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content, encoding="utf-8", newline="\n")
        return f"created {path}"

    def show_diff(self) -> str:
        return git_ops.diff(self.root)[:MAX_OUTPUT_CHARS] or "(no changes)"

    def run_checks(self) -> str:
        """app/ 의 .py 파일을 파싱만 한다. 어떤 파일도 만들지 않는다."""
        import ast

        errors = []
        for file in sorted((self.root / WRITE_ROOT).rglob("*.py")):
            if BLOCKED_PARTS & set(file.relative_to(self.root).parts) or file.is_symlink():
                continue
            try:
                ast.parse(file.read_text(encoding="utf-8"), filename=file.relative_to(self.root).as_posix())
            except SyntaxError as exc:
                errors.append(f"{file.relative_to(self.root).as_posix()}:{exc.lineno}: {exc.msg}")
        return "syntax ok" if not errors else "syntax errors:\n" + "\n".join(errors)[:MAX_OUTPUT_CHARS]

    # ---- 앱 단위 테스트 -----------------------------------------------------------

    def run_tests(self, timeout: float = 300.0) -> TestResult:
        """tests/app 을 pytest로 돌린다. 시험 파일은 Fixer가 읽거나 고칠 수 없는 tests/ 에 있다.

        고친 코드를 실제로 실행하므로, 먼저 변경에 프로세스·네트워크·파일 삭제 같은 위험한 호출이 있는지 훑고
        있으면 실행하지 않는다. 실행할 때는 비밀이 든 환경변수를 넘기지 않고, DB에는 닿을 수 없는 주소를 준다.
        """
        target = self.root / TEST_PATH
        if not target.is_dir():
            return TestResult(False, False, f"no app tests found: {TEST_PATH}/ does not exist in this checkout")

        findings = code_scan.scan_diff(git_ops.diff(self.root))
        if findings:
            listing = "; ".join(f"{f.file}:{f.line} {f.kind}" for f in findings[:5])
            return TestResult(False, False, f"tests were not run: the change contains risky calls ({listing}). Remove them.")

        scratch = Path(tempfile.mkdtemp(prefix="fixer-tests-"))
        env = {k: v for k, v in os.environ.items() if k.upper() in SAFE_ENV}
        env.update({
            "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": str(self.root), "PYTHONIOENCODING": "utf-8",
            "POSTGRES_USER": "test", "POSTGRES_PASSWORD": "test", "POSTGRES_DB": "test",
            "POSTGRES_HOST": "127.0.0.1", "POSTGRES_PORT": "1",  # 닿을 수 없는 주소: 시험이 실제 DB를 건드리지 않는다
            "ADMIN_TOKEN": "test-admin-token", "LOG_FILE": str(scratch / "app.log"),
        })
        command = [sys.executable, "-m", "pytest", TEST_PATH, "-q", "-x", "-p", "no:cacheprovider", "--no-header", "--tb=short"]
        try:
            result = subprocess.run(command, cwd=self.root, env=env, capture_output=True, text=True, encoding="utf-8",
                                    errors="replace", timeout=timeout)
        except subprocess.TimeoutExpired:
            return TestResult(False, True, f"tests timed out after {timeout:g}s")
        output = (result.stdout + result.stderr).strip()
        if result.returncode == 0:
            return TestResult(True, True, output[-MAX_TEST_OUTPUT_CHARS:])
        if result.returncode == 5:
            return TestResult(False, True, "no tests were collected")
        return TestResult(False, True, "tests failed:\n" + output[-MAX_TEST_OUTPUT_CHARS:])

    # ---- 호출 -------------------------------------------------------------------

    def call(self, name: str, arguments: dict[str, Any]) -> str:
        """도구를 실행하고 모델에게 돌려줄 문자열을 만든다. 오류도 문자열로 돌려준다."""
        handlers = {
            "list_files": self.list_files, "read_file": self.read_file, "search": self.search,
            "replace_in_file": self.replace_in_file, "create_file": self.create_file,
            "show_diff": self.show_diff, "run_checks": self.run_checks, "run_tests": self._run_tests_for_model,
        }
        handler = handlers.get(name)
        if handler is None:
            return f"error: unknown tool {name}"
        try:
            return handler(**arguments)
        except ToolError as exc:
            return f"error: {exc}"
        except TypeError as exc:
            return f"error: bad arguments: {exc}"
        except (OSError, ValueError) as exc:
            return f"error: {type(exc).__name__}: {exc}"

    def _run_tests_for_model(self) -> str:
        result = self.run_tests()
        return ("tests passed\n" + result.output) if result.passed else result.output
