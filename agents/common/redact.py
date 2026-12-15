"""비밀 값 가리기와 로그 한 줄 정리. 로그를 기록하거나 다른 곳으로 보내기 전에 쓴다."""

import re
from collections.abc import Iterable

REDACTED = "[REDACTED]"

# (패턴, 바꿀 방식). 앞에서부터 차례로 적용한다.
_KEY_VALUE = re.compile(
    r"(?i)\b(authorization|x-admin-token|api[_-]?key|secret|token|password|passwd|pwd)(\"?\s*[:=]\s*\"?)(?:bearer\s+)?[^\s\",}&]{4,}"
)
_BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}")
_API_KEY = re.compile(r"\bsk-[A-Za-z0-9_-]{10,}")
_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*")
_URL_CREDENTIALS = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://[^\s:/@]+:)([^\s@/]+)@")
_SQL_PASSWORD = re.compile(r"(?i)\b(password|passwd)\s+'[^']*'")
_LONG_HEX = re.compile(r"\b[0-9a-fA-F]{32,}\b")

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def redact(text: str, secrets: Iterable[str] = ()) -> str:
    """알려진 비밀 값과 비밀처럼 보이는 패턴을 [REDACTED]로 바꾼다."""
    for secret in secrets:
        if secret and len(secret) >= 6:
            text = text.replace(secret, REDACTED)
    text = _URL_CREDENTIALS.sub(lambda m: f"{m.group(1)}{REDACTED}@", text)
    text = _SQL_PASSWORD.sub(lambda m: f"{m.group(1)} '{REDACTED}'", text)
    text = _KEY_VALUE.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", text)
    for pattern in (_BEARER, _API_KEY, _JWT, _LONG_HEX):
        text = pattern.sub(REDACTED, text)
    return text


def clean_line(text: str, max_chars: int = 300) -> str:
    """제어 문자와 색상 코드를 지우고, 비밀을 가린 뒤 max_chars로 자른다 (가리는 것이 먼저)."""
    text = _ANSI.sub("", text)
    text = _CONTROL.sub("", text.replace("\r", " "))
    text = redact(text)
    if len(text) > max_chars:
        text = text[: max_chars - 1] + "…"
    return text
