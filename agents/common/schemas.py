"""Watcher와 Fixer가 주고받는 메시지의 JSON 스키마. 받은 쪽이 먼저 검증하고, 맞지 않으면 거부한다.

스키마의 목적은 두 가지다.
- 형식 오류나 버그를 일찍 잡는다 (필드 누락, 잘못된 타입).
- 메시지로 들어오는 텍스트의 크기와 모양을 제한한다. 모르는 키는 허용하지 않고, 문자열과 배열에는 길이 상한이 있다.
  로그 원문이 섞여 들어오는 필드(lines, summary 등)가 모델의 입력을 무한정 키우지 못하게 하는 방어선이다.
"""

import json
from typing import Any

from jsonschema import Draft202012Validator

from agents.common import protocol

MAX_MESSAGE_CHARS = 40_000  # 메시지 하나(JSON 문자열)의 최대 크기. 파싱하기 전에 검사한다.
MAX_ERRORS_SHOWN = 4

ID = {"type": "string", "pattern": r"^[A-Za-z0-9#._:-]{1,80}$"}
TEXT_S = {"type": "string", "maxLength": 300}
TEXT_M = {"type": "string", "maxLength": 800}
TEXT_L = {"type": "string", "maxLength": 2000}
LOG_LINE = {"type": "string", "maxLength": 320}  # 도구가 300자로 자르므로 약간의 여유
SCALAR = {"type": ["string", "number", "boolean", "null"], "maxLength": 300}
SMALL_OBJECT = {"type": "object", "maxProperties": 30, "additionalProperties": {"type": ["string", "number", "boolean", "null", "object", "array"]}}
TOOL_NAMES = [
    "get_active_problems", "get_item_history", "get_coupon_stats", "get_host_summary", "get_container_status",
    "get_app_logs", "get_postgres_logs", "get_container_status_and_logs", "llm",
]


def _obj(required: list[str], properties: dict, name: str) -> dict:
    """모르는 키를 허용하지 않는 객체 스키마."""
    return {
        "type": "object",
        "required": ["type", *required],
        "additionalProperties": False,
        "properties": {"type": {"const": name}, **properties},
    }


EVIDENCE_ITEM = {
    "type": "object",
    "required": ["source"],
    "additionalProperties": False,
    "properties": {
        "source": {"enum": TOOL_NAMES},
        "args": SMALL_OBJECT,
        "retrieved_at": {"type": "string", "maxLength": 40},
        "untrusted": {"type": "boolean"},
        "summary": {"type": ["object", "null"], "maxProperties": 30},
        "lines": {"type": "array", "maxItems": 15, "items": LOG_LINE},
        "truncated": {"type": "boolean"},
        "error": TEXT_S,
        "result": {"type": "string", "maxLength": 1300},
    },
}

LOG_VIEW = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "summary": {"type": ["object", "null"], "maxProperties": 30},
        "sample_lines": {"type": "array", "maxItems": 20, "items": LOG_LINE},
        "error": TEXT_S,
    },
}

SCHEMAS: dict[str, dict] = {
    # ---- Watcher -> Fixer ----
    "incident_report": _obj(
        ["incident_id", "summary"],
        {
            "incident_id": ID,
            "detected_at": {"type": "string", "maxLength": 40},
            "summary": {"type": "string", "maxLength": 700},
            "symptoms": {"type": "array", "maxItems": 8, "items": {"type": "string", "maxLength": 200}},
            "active_problems": {
                "type": "array", "maxItems": 20,
                "items": {"type": "object", "additionalProperties": False,
                          "properties": {"name": TEXT_S, "severity": {"type": ["string", "null"], "maxLength": 20},
                                         "since": {"type": ["string", "null"], "maxLength": 40}}},
            },
            "coupon_stats": SMALL_OBJECT,
            "log_counts_5m": {"type": ["object", "null"], "maxProperties": 10},
            "host": SMALL_OBJECT,
            "log_evidence": {
                "type": "object", "additionalProperties": False,
                "properties": {
                    "available": {"type": "boolean"}, "reason": TEXT_S, "untrusted": {"type": "boolean"}, "notice": TEXT_M,
                    "window_minutes": {"type": "integer", "minimum": 1, "maximum": 1440},
                    "app_log": LOG_VIEW, "postgres_log": LOG_VIEW,
                    "containers_needing_attention": {"type": ["array", "object"], "maxItems": 10, "maxProperties": 10},
                },
            },
            "reported_by": {"type": "string", "maxLength": 100},
        },
        "incident_report",
    ),
    "no_incident": _obj([], {"open": {"type": "integer", "minimum": 0, "maximum": 100}, "waiting_for_report": {"type": "boolean"}}, "no_incident"),
    "answer": _obj(
        ["answer"],
        {
            "incident_id": {"type": ["string", "null"], "pattern": r"^[A-Za-z0-9#._:-]{1,80}$"},
            "question": {"type": "string", "maxLength": 500},
            "answer": TEXT_M,
            "evidence": {"type": "array", "maxItems": 12, "items": EVIDENCE_ITEM},
            "untrusted_evidence": {"type": "boolean"},
            "answered_by": {"type": "string", "maxLength": 100},
        },
        "answer",
    ),
    "verify_result": _obj(
        ["verdict", "resolved", "checks"],
        {
            "incident_id": {"type": ["string", "null"], "maxLength": 80},
            "verdict": {"enum": ["resolved", "still_failing", "inconclusive"]},
            "resolved": {"type": "boolean"},
            "checks": {
                "type": "array", "maxItems": 10,
                "items": {"type": "object", "required": ["name", "ok"], "additionalProperties": False,
                          "properties": {"name": {"type": "string", "maxLength": 60}, "expected": SCALAR, "actual": SCALAR, "ok": {"type": "boolean"}}},
            },
            "metrics": SMALL_OBJECT,
            "fresh_sample": {"type": "boolean"},
            "notes": {"type": "string", "maxLength": 500},
        },
        "verify_result",
    ),
    "ack": _obj(
        [],
        {k: TEXT_S for k in ("note", "branch", "stopped", "ignored", "error", "detail")} | {"closed": {"type": "boolean"}},
        "ack",
    ),
    # ---- Fixer -> Watcher ----
    "poll": _obj([], {"seen": {"type": "array", "maxItems": 20, "items": {"type": "string", "maxLength": 80}}}, "poll"),
    "question": _obj(["question"], {"incident_id": {"type": ["string", "null"], "maxLength": 80}, "question": {"type": "string", "minLength": 1, "maxLength": 500}}, "question"),
    "fix_proposal": _obj(
        ["incident_id", "branch", "root_cause", "change_summary"],
        {
            "incident_id": {"type": "string", "maxLength": 80},
            "branch": {"type": "string", "pattern": r"^fixer/[a-z0-9][a-z0-9._-]{0,80}$"},
            "root_cause": TEXT_L,
            "change_summary": TEXT_L,
            "files": {"type": "array", "maxItems": 50, "items": {"type": "string", "maxLength": 200}},
        },
        "fix_proposal",
    ),
    "verify_request": _obj(
        ["incident_id"],
        {"incident_id": {"type": "string", "maxLength": 80}, "branch": {"type": "string", "maxLength": 100},
         "previous_result": {"type": "object", "maxProperties": 10}},
        "verify_request",
    ),
}

_VALIDATORS = {name: Draft202012Validator(schema) for name, schema in SCHEMAS.items()}


def validate(message: dict[str, Any]) -> list[str]:
    """스키마 오류 목록. 비어 있으면 통과."""
    validator = _VALIDATORS.get(message.get("type"))
    if validator is None:
        return [f"no schema for message type {message.get('type')!r}"]
    errors = sorted(validator.iter_errors(message), key=lambda e: list(e.absolute_path))
    out = []
    for error in errors[:MAX_ERRORS_SHOWN]:
        where = "/".join(str(p) for p in error.absolute_path) or "(message)"
        out.append(f"{where}: {error.message[:160]}")
    if len(errors) > MAX_ERRORS_SHOWN:
        out.append(f"... and {len(errors) - MAX_ERRORS_SHOWN} more")
    return out


def check(text: str, expected: tuple[str, ...] | None = None) -> tuple[dict | None, list[str]]:
    """메시지 글을 검증한다. (메시지, 오류 목록). 오류가 있으면 메시지는 None.

    expected를 주면 그 종류의 메시지만 받아들인다 (예: 질문에 대한 답은 answer 또는 ack).
    """
    if not isinstance(text, str) or len(text) > MAX_MESSAGE_CHARS:
        return None, [f"message is larger than {MAX_MESSAGE_CHARS} characters"]
    try:
        value = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None, ["message is not valid JSON"]
    if not isinstance(value, dict) or value.get("type") not in protocol.TYPES:
        return None, ["message has no known type"]
    if expected is not None and value["type"] not in expected:
        return None, [f"expected {' or '.join(expected)}, got {value['type']}"]
    errors = validate(value)
    return (None, errors) if errors else (value, [])
