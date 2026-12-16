"""logs/a2a.jsonl을 읽어 화면용 대화 목록으로 바꾼다. 파일은 읽기만 한다."""

import json
import os
import re
from collections import OrderedDict
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))
_UTC_TIME = re.compile(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}(?::\d{2})?)(?:\.\d+)?\s*(?:UTC|Z\b|\+00:00)")


def to_kst(text: str) -> str:
    """문장 안의 UTC 시각을 한국 시간으로 바꾼다."""

    def replace(match: re.Match) -> str:
        try:
            moment = datetime.fromisoformat(f"{match[1]}T{match[2]}").replace(tzinfo=timezone.utc).astimezone(KST)
        except ValueError:
            return match[0]
        clock = moment.strftime("%H:%M:%S" if match[2].count(":") == 2 else "%H:%M")
        return f"{moment.month}월 {moment.day}일 {clock} (한국 시간)"

    return _UTC_TIME.sub(replace, text)

TAIL_BYTES = 2 * 1024 * 1024  # 파일 끝에서 이만큼만 읽는다
MAX_TEXT = 600
POLL_KINDS = {"poll", "poll_reply"}
MAX_TURNS_SHOWN = 60

TYPE_LABEL = {
    "incident_report": "장애 보고", "fix_proposal": "수정안", "verify_request": "재검증 요청",
    "verify_result": "재검증 결과", "question": "질문", "answer": "답변", "ack": "확인", "no_incident": "장애 없음",
}


def read_entries(path: str, tail_bytes: int = TAIL_BYTES) -> list[dict]:
    try:
        with open(path, "rb") as file:
            size = file.seek(0, os.SEEK_END)
            file.seek(max(0, size - tail_bytes))
            raw = file.read()
    except OSError:
        return []
    lines = raw.split(b"\n")
    if size > tail_bytes:
        lines = lines[1:]  # 잘린 첫 줄
    entries = []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return sorted(entries, key=lambda e: str(e.get("time", "")))


def _parse_time(value) -> datetime | None:
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _sender(entry: dict) -> tuple[str, str]:
    names = {"watcher": "Watcher", "fixer": "Fixer"}
    me = names.get(entry.get("agent"), entry.get("agent") or "?")
    peer = names.get(entry.get("peer")) or ("Fixer" if me == "Watcher" else "Watcher")
    return (me, peer) if entry.get("direction") == "out" else (peer, me)


def _data_block(message: dict) -> dict | None:
    """증상 데이터(명령이 아님)로 보여 줄 값."""
    data = {}
    stats = message.get("coupon_stats") or (message.get("metrics") if message.get("type") == "verify_result" else None)
    if isinstance(stats, dict):
        data.update({k: v for k, v in list(stats.items())[:8] if isinstance(v, (str, int, float, bool)) or v is None})
    if message.get("type") == "fix_proposal":
        for key in ("branch", "files"):
            if message.get(key):
                data[key] = message[key]
    return data or None


def _readable(text: str) -> tuple[str, dict | None, str | None]:
    """(본문, 증상 데이터, 메시지 종류)"""
    try:
        message = json.loads(text)
    except (TypeError, ValueError):
        message = None
    if not isinstance(message, dict):
        return to_kst(str(text))[:MAX_TEXT], None, None
    kind = message.get("type")
    body = (message.get("summary") or message.get("change_summary") or message.get("answer")
            or message.get("question") or message.get("notes") or message.get("note") or "")
    if not body and kind == "verify_result":
        body = f"판정: {message.get('verdict')}"
    return to_kst(str(body))[:MAX_TEXT] or TYPE_LABEL.get(kind, kind or ""), _data_block(message), kind


def build(entries: list[dict]) -> OrderedDict:
    """context_id별로 메시지, guard 이벤트, 토큰 합계를 모은다."""
    conversations: OrderedDict[str, dict] = OrderedDict()
    for entry in entries:
        context_id = entry.get("context_id") or entry.get("conversation_id")
        if not context_id or context_id == "poll" or entry.get("kind") in POLL_KINDS:
            continue
        conv = conversations.setdefault(context_id, {
            "id": context_id, "messages": [], "events": [], "tokens": 0, "turns": 0, "ended": None,
            "started_at": entry.get("time"), "updated_at": entry.get("time"), "title": None,
            "pending_approval": False,
        })
        conv["updated_at"] = entry.get("time") or conv["updated_at"]
        event = entry.get("event")
        if event == "llm_usage":
            conv["tokens"] += int(entry.get("prompt_tokens") or 0) + int(entry.get("completion_tokens") or 0)
        elif event == "guard":
            conv["turns"] = max(conv["turns"], int(entry.get("turns") or 0))
            conv["tokens"] = max(conv["tokens"], int(entry.get("tokens_used") or 0))
            conv["events"].append({"time": entry.get("time"), "action": entry.get("action"),
                                   "reason": entry.get("reason"), "detail": str(entry.get("detail") or "")[:200]})
            if entry.get("action") == "stop":
                conv["ended"] = entry.get("reason") or "stop"
        elif event == "owner_check_waiting":
            conv["events"].append({"time": entry.get("time"), "action": "owner_check", "reason": None,
                                   "detail": "주인 확인 대기"})
        elif entry.get("direction"):
            sender, receiver = _sender(entry)
            text, data, kind = _readable(entry.get("text", ""))
            conv["messages"].append({"time": entry.get("time"), "from": sender, "to": receiver, "text": text,
                                     "data": data, "kind": kind, "state": entry.get("state")})
            if kind == "incident_report" and not conv["title"]:
                conv["title"] = text[:40] + ("…" if len(text) > 40 else "")
            conv["pending_approval"] = kind == "fix_proposal"
            if kind == "verify_result":
                conv["pending_approval"] = False
    for conv in conversations.values():
        conv["turn_count"] = max(conv["turns"], len(conv["messages"]))
        conv["title"] = conv["title"] or "Agent 대화"
        conv["status"] = f"중단 · {conv['ended']}" if conv["ended"] else (
            "진행 중 · 승인 대기" if conv["pending_approval"] else "진행 중")
    return OrderedDict(sorted(conversations.items(), key=lambda item: str(item[1]["updated_at"])))  # 오래된 것 먼저


def summary_item(conv: dict) -> dict:
    return {k: conv[k] for k in ("id", "title", "status", "turn_count", "tokens", "started_at", "updated_at")}


def detail(conv: dict) -> dict:
    out = dict(conv)
    out["messages"] = conv["messages"][-MAX_TURNS_SHOWN:]
    out["events"] = conv["events"][-20:]
    return out


def agent_states(entries: list[dict], conversations: OrderedDict) -> dict:
    """서버 로그에서 알 수 있는 만큼만. Fixer의 상세 상태는 Fixer가 로그에 남긴 것만 보인다."""
    last = next(reversed(conversations.values()), None)
    now = datetime.now(timezone.utc)
    last_time = _parse_time(entries[-1].get("time")) if entries else None
    stale = last_time is None or (now - last_time).total_seconds() > 300
    stop = last["ended"] if last else None
    watcher = "대기 중"
    if any(e.get("event") == "report_ready" for e in entries[-200:]):
        watcher = "보고 완료"
    fixer = "승인 대기" if last and last["pending_approval"] and not stop else ("중단" if stop else "대기 중")
    return {
        "watcher": {"state": watcher, "note": "서버 · 장애 보고를 Fixer에게 전달"},
        "fixer": {"state": fixer, "note": "내 PC · PR 생성 전 사람 승인 필요"},
        "turns": last["turn_count"] if last else 0,
        "tokens": last["tokens"] if last else 0,
        "stopped": stop,
        "log_stale": stale,
    }
