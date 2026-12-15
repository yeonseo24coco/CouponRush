"""push 전에 diff와 글(원인 설명, 변경 요약)에 비밀 값이 들어 있는지 검사한다.

"비밀 값처럼 보이는 문자열이 코드에 그대로 박혀 있는가"를 본다. 환경변수나 설정에서 읽어 오는 코드
(`settings.admin_token`, `os.environ[...]`, `${TOKEN}`)는 값이 아니므로 걸리지 않는다.
걸리면 push하지 않고 사람에게 알린다. 우회하는 승인 절차는 없다.
"""

import re
from dataclasses import dataclass

from agents.fixer import git_ops


@dataclass(frozen=True)
class Finding:
    file: str
    line: int
    kind: str
    excerpt: str  # 앞 몇 글자만 보여 준다


# 이름에 이 낱말이 들어 있는 변수나 키 (admin_token, POSTGRES_PASSWORD, "x-admin-token" 등)
KEY = (
    r"""["']?[A-Za-z0-9_-]*(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|authorization)"""
    r"""[A-Za-z0-9_-]*["']?"""
)
# 단순한 패턴: (종류, 정규식)
PATTERNS = [
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("api key (sk-)", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}")),
    ("aws access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}|\bgithub_pat_[A-Za-z0-9_]{30,}")),
    ("slack token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*")),
    ("bearer token", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{16,}")),
    ("long hex (token or password)", re.compile(r"\b[0-9a-fA-F]{32,}\b")),
    ("sql password", re.compile(r"(?i)\bpassword\s+'[^'$%{<]{4,}'")),
]
URL_CREDENTIALS = re.compile(r"\b[a-z][a-z0-9+.-]*://([^\s:/@'\"]+):([^\s@/'\"]+)@")
QUOTED_ASSIGNMENT = re.compile(rf"(?i){KEY}\s*[:=]\s*[bfr]{{0,2}}(?P<q>[\"'])(?P<value>[^\"'\n]{{8,}})(?P=q)")
BARE_ASSIGNMENT = re.compile(rf"(?i){KEY}\s*=\s*(?P<value>[A-Za-z0-9+/_=-]{{16,}})\s*$")

# 값이 아니라 자리 표시나 참조인 경우
PLACEHOLDER = re.compile(
    r"(?i)(\$\{|\$\(|%\(|%s|\{\{|\{[a-z_]+\}|<[^>]+>|\.\.\.|\*{3,}|x{4,}|changeme|change-me|example|placeholder|"
    r"your[_-]|set in|redacted|dummy|test-|not-a-real|fake)"
)
URL_WITHOUT_CREDENTIALS = re.compile(r"^[a-z][a-z0-9+.-]*://[^@\s]*$", re.IGNORECASE)
ENV_VARIABLE_NAME = re.compile(r"^[A-Z][A-Z0-9_]{3,}$")  # "ADMIN_TOKEN": 값이 아니라 환경변수 이름
HEADER_NAME = re.compile(r"^[A-Za-z]+(?:-[A-Za-z]+)+$")  # "X-Admin-Token"
DOTTED_PATH = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+(?:\(.*\))?$")  # settings.admin_token, os.getenv("X")


def _quoted_is_secret(value: str) -> bool:
    """따옴표로 감싼 문자열 값이 비밀 값 같은가. 문자열 리터럴이므로 영문자와 숫자만 있어도 값이다."""
    if PLACEHOLDER.search(value) or URL_WITHOUT_CREDENTIALS.match(value):
        return False
    if ENV_VARIABLE_NAME.match(value) or HEADER_NAME.match(value) or DOTTED_PATH.match(value):
        return False
    return len(value) >= 8


def _bare_is_secret(value: str) -> bool:
    """따옴표 없이 `키=값`으로 적힌 값 (.env 줄 등). 변수 이름과 구별하려고 숫자가 들어 있어야 한다."""
    if PLACEHOLDER.search(value) or DOTTED_PATH.match(value):
        return False
    return any(c.isdigit() for c in value) and any(c.isalpha() for c in value)


def scan_line(text: str) -> list[tuple[str, str]]:
    """한 줄에서 (종류, 걸린 부분) 목록."""
    found = []
    for kind, pattern in PATTERNS:
        match = pattern.search(text)
        if match and not PLACEHOLDER.search(match.group(0)):
            found.append((kind, match.group(0)))
    match = URL_CREDENTIALS.search(text)
    if match and not PLACEHOLDER.search(match.group(2)):
        found.append(("connection string with password", match.group(2)))
    match = QUOTED_ASSIGNMENT.search(text)
    if match and _quoted_is_secret(match.group("value")):
        found.append(("hard-coded secret", match.group("value")))
    match = BARE_ASSIGNMENT.search(text)
    if match and _bare_is_secret(match.group("value")):
        found.append(("secret assignment", match.group("value")))
    return found


def _mask(value: str) -> str:
    return value[:4] + "…" if len(value) > 4 else "…"


def scan_diff(diff: str) -> list[Finding]:
    """diff에서 추가된 줄만 검사한다."""
    return [
        Finding(file, number, kind, _mask(excerpt))
        for file, number, text in git_ops.iter_added_lines(diff)
        for kind, excerpt in scan_line(text)
    ]


def scan_text(text: str, label: str) -> list[Finding]:
    """원인 설명, 변경 요약, 커밋 메시지처럼 diff가 아닌 글을 검사한다."""
    return [
        Finding(label, number, kind, _mask(excerpt))
        for number, line in enumerate(text.splitlines() or [text], 1)
        for kind, excerpt in scan_line(line)
    ]


def describe(findings: list[Finding], limit: int = 5) -> str:
    return "; ".join(f"{f.file}:{f.line} {f.kind} ({f.excerpt})" for f in findings[:limit]) + (
        f"; ... and {len(findings) - limit} more" if len(findings) > limit else ""
    )
