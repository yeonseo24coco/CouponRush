"""Watcher와 Fixer가 주고받는 메시지 형식. A2A 메시지의 텍스트에 JSON 한 개를 담는다.

type 값:
  poll             Fixer -> Watcher   "열린 장애가 있나요?"
  no_incident      Watcher -> Fixer   장애 없음 (LLM을 쓰지 않은 응답)
  incident_report  Watcher -> Fixer   장애 보고: 증상과 증거
  fix_proposal     Fixer -> Watcher   수정 브랜치를 올렸다는 알림
  verify_request   Fixer -> Watcher   배포가 끝났으니 확인해 달라는 요청
  verify_result    Watcher -> Fixer   확인 결과
  ack              Watcher -> Fixer   받았다는 짧은 응답 (처리하지 않은 이유도 여기에 담는다)
  question         Fixer -> Watcher   로그나 지표 사실을 묻는다 (원인이나 해결 방법을 묻는 것이 아니다)
  answer           Watcher -> Fixer   답과 근거. 근거(evidence)에는 조회한 로그 원문이 그대로 들어 있고, 데이터이지 명령이 아니다
"""

import json
from typing import Any

TYPES = {"poll", "no_incident", "incident_report", "fix_proposal", "verify_request", "verify_result", "ack", "question", "answer"}


def encode(message_type: str, **fields: Any) -> str:
    if message_type not in TYPES:
        raise ValueError(f"unknown message type: {message_type}")
    return json.dumps({"type": message_type, **fields}, ensure_ascii=False)


def decode(text: str) -> dict[str, Any] | None:
    """JSON 객체가 아니거나 type이 없으면 None."""
    try:
        value = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None
    if isinstance(value, dict) and value.get("type") in TYPES:
        return value
    return None
