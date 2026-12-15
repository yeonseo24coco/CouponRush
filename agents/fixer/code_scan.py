"""고친 코드를 실행(pytest)하기 전에, 변경에 위험한 호출이 있는지 훑는다.

앱 코드를 고치는 데에는 프로세스를 띄우거나, 네트워크에 접속하거나, 파일을 지우거나, 코드를 문자열로 실행할
일이 없다. 그런 호출이 추가된 줄에 있으면 시험을 돌리지 않고 되돌려 보낸다.
완벽한 방어가 아니라 (문자열로 이어 붙이는 등 우회할 수 있다) 명백한 경우를 실행 전에 거르는 장치다.
이 검사를 통과해도 사람이 diff를 읽고 승인하는 단계가 따로 있다.
"""

import re
from dataclasses import dataclass

from agents.fixer import git_ops

RULES = [
    ("process", re.compile(r"\b(?:subprocess|os\.(?:system|popen|exec\w*|spawn\w*|fork)|pty|multiprocessing)\b")),
    ("network", re.compile(r"\b(?:socket|urllib|requests|httpx|aiohttp|http\.client|ftplib|smtplib|telnetlib|websockets?)\b")),
    ("dynamic code", re.compile(r"\b(?:eval|exec|compile|__import__|importlib|runpy)\s*\(|\bimportlib\b")),
    ("file removal", re.compile(r"\b(?:shutil\.(?:rmtree|move|copy\w*)|os\.(?:remove|unlink|rmdir|removedirs|rename|replace|chmod|chown))\b|\.(?:unlink|rmdir|rmtree)\s*\(")),
    ("file write", re.compile(r"""\bopen\s*\([^)]*,\s*['"][^'"]*[wax+][^'"]*['"]|\.(?:write_text|write_bytes)\s*\(""")),
    ("native code", re.compile(r"\b(?:ctypes|cffi|pickle|marshal|shelve)\b")),
    ("interpreter state", re.compile(r"\bsys\.(?:modules|path|meta_path)\b|\bbuiltins\b|\b__builtins__\b")),
]


@dataclass(frozen=True)
class Finding:
    file: str
    line: int
    kind: str
    text: str


def scan_diff(diff: str) -> list[Finding]:
    findings = []
    for file, number, text in git_ops.iter_added_lines(diff):
        if not file.endswith(".py"):
            continue
        for kind, pattern in RULES:
            if pattern.search(text):
                findings.append(Finding(file, number, kind, text.strip()[:120]))
                break
    return findings
