"""Watcher가 쓰는 문장 속 UTC 시각을 한국 시간으로 바꾼다. 모델의 계산에 맡기지 않는다."""

import re
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))
_UTC_TIME = re.compile(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}(?::\d{2})?)(?:\.\d+)?\s*(?:UTC|Z\b|\+00:00)")


def to_kst(text: str) -> str:
    def replace(match: re.Match) -> str:
        try:
            moment = datetime.fromisoformat(f"{match[1]}T{match[2]}").replace(tzinfo=timezone.utc).astimezone(KST)
        except ValueError:
            return match[0]
        clock = moment.strftime("%H:%M:%S" if match[2].count(":") == 2 else "%H:%M")
        return f"{moment.month}월 {moment.day}일 {clock} (한국 시간)"

    return _UTC_TIME.sub(replace, text)
