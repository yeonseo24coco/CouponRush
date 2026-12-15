"""Fixer가 쓰는 도구. 작업 폴더 밖으로 나갈 수 없고, 읽기와 쓰기 범위가 정해져 있다.

임의 셸, 네트워크, git push는 여기에 없다. push는 사람이 승인한 뒤에 main.py가 한다.
"""

import ast
import re
from pathlib import Path
from typing import Any

READ_ROOTS = ("app", "requirements.txt", "Dockerfile", "docker-compose.yml")
WRITE_ROOT = "app"
MAX_FILE_BYTES = 200_000
MAX_READ_LINES = 400
MAX_SEARCH_HITS = 40
MAX_OUTPUT_CHARS = 12_000
BLOCKED_PARTS = {".git", "__pycache__", ".venv", "node_modules"}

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
        "name": "replace_in_file", "description": "app/ 안의 파일에서 old 문자열을 new로 바꾼다. old는 파일에 정확히 한 번만 나와야 한다.",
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
        "name": "ask_watcher", "description": "Watcher(감시 Agent)에게 로그나 지표의 사실을 묻는다 (시도당 최대 3번). "
        "답에는 Watcher가 조회한 로그 근거가 붙는다. 원인이나 해결 방법은 알려 주지 않는다.",
        "parameters": {"type": "object", "properties": {"question": {"type": "string"}}, "required": ["question"]}}},
    {"type": "function", "function": {
        "name": "finish", "description": "수정을 마친다. 원인과 변경 내용을 적는다.",
        "parameters": {"type": "object", "properties": {
            "root_cause": {"type": "string"}, "change_summary": {"type": "string"}},
            "required": ["root_cause", "change_summary"]}}},
]


class ToolError(Exception):
    """모델에게 그대로 돌려줄 오류 메시지."""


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
        target = (self.root / normalized).resolve()
        try:
            rel = target.relative_to(self.root)
        except ValueError:
            raise ToolError("path is outside the workspace") from None
        parts = rel.parts
        if not parts:
            raise ToolError("path is the workspace root")
        if BLOCKED_PARTS & set(parts) or any(p.startswith(".env") for p in parts):
            raise ToolError(f"path is not accessible: {rel.as_posix()}")
        if write:
            if parts[0] != WRITE_ROOT or len(parts) < 2:
                raise ToolError(f"you can only write inside {WRITE_ROOT}/")
        elif parts[0] not in READ_ROOTS:
            raise ToolError(f"not accessible: {rel.as_posix()} (readable: {', '.join(READ_ROOTS)})")
        return rel

    def _file(self, path: str, *, write: bool = False) -> Path:
        rel = self._rel(path, write=write)
        return self.root / rel

    def _readable_files(self, base: Path) -> list[Path]:
        if base.is_file():
            return [base]
        return sorted(
            p for p in base.rglob("*")
            if p.is_file() and not (BLOCKED_PARTS & set(p.relative_to(self.root).parts))
            and not any(part.startswith(".env") for part in p.relative_to(self.root).parts)
            and p.stat().st_size <= MAX_FILE_BYTES
        )

    # ---- 도구 -----------------------------------------------------------------

    def list_files(self, path: str = ".") -> str:
        if path in (".", "", "./"):
            entries = [f"{name}/" if (self.root / name).is_dir() else name for name in READ_ROOTS if (self.root / name).exists()]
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
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content, encoding="utf-8", newline="\n")
        return f"created {path}"

    def show_diff(self) -> str:
        from agents.fixer import git_ops

        return git_ops.diff(self.root)[:MAX_OUTPUT_CHARS] or "(no changes)"

    def run_checks(self) -> str:
        """app/ 의 .py 파일을 파싱만 한다. 어떤 파일도 만들지 않는다."""
        errors = []
        for file in sorted((self.root / WRITE_ROOT).rglob("*.py")):
            if BLOCKED_PARTS & set(file.relative_to(self.root).parts):
                continue
            try:
                ast.parse(file.read_text(encoding="utf-8"), filename=file.relative_to(self.root).as_posix())
            except SyntaxError as exc:
                errors.append(f"{file.relative_to(self.root).as_posix()}:{exc.lineno}: {exc.msg}")
        return "syntax ok" if not errors else "syntax errors:\n" + "\n".join(errors)[:MAX_OUTPUT_CHARS]

    # ---- 호출 -------------------------------------------------------------------

    def call(self, name: str, arguments: dict[str, Any]) -> str:
        """도구를 실행하고 모델에게 돌려줄 문자열을 만든다. 오류도 문자열로 돌려준다."""
        handlers = {
            "list_files": self.list_files, "read_file": self.read_file, "search": self.search,
            "replace_in_file": self.replace_in_file, "create_file": self.create_file,
            "show_diff": self.show_diff, "run_checks": self.run_checks,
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
        except OSError as exc:
            return f"error: {type(exc).__name__}: {exc}"
