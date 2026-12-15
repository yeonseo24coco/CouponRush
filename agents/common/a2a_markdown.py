"""a2a.jsonl 파일들을 합쳐 제출용 Markdown 대화록으로 바꾼다."""

import json
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from agents.common import a2a_summary

NAMES = {"watcher": "Watcher", "fixer": "Fixer"}


def load(paths) -> list[dict]:
    entries = []
    for path in paths:
        for number, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}:{number}: not valid JSON ({exc})") from exc
    return entries


def merge(entries: list[dict]) -> list[dict]:
    """같은 메시지가 보낸 쪽과 받은 쪽 로그에 둘 다 있으면 보낸 쪽 하나만 남기고, 시간순으로 정렬한다."""
    seen: dict[str, dict] = {}
    others = []
    for entry in entries:
        message_id = entry.get("message_id")
        if entry.get("event") == "guard" or not message_id:
            others.append(entry)
            continue
        current = seen.get(message_id)
        if current is None or (entry.get("direction") == "out" and current.get("direction") != "out"):
            seen[message_id] = entry
    return sorted([*seen.values(), *others], key=lambda e: e.get("time", ""))


def _speaker(entry: dict) -> tuple[str, str]:
    """(보낸 Agent, 받은 Agent)"""
    me = NAMES.get(entry.get("agent"), entry.get("agent") or "?")
    peer = NAMES.get(entry.get("peer"), entry.get("peer")) or ("Fixer" if me == "Watcher" else "Watcher")
    return (me, peer) if entry.get("direction") == "out" else (peer, me)


def _time(entry: dict) -> str:
    try:
        return datetime.fromisoformat(entry["time"]).astimezone().strftime("%H:%M:%S")
    except (KeyError, ValueError):
        return entry.get("time", "?")


def _body(text: str) -> str:
    try:
        value = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        value = None
    if isinstance(value, (dict, list)):
        return "```json\n" + json.dumps(value, ensure_ascii=False, indent=2) + "\n```"
    quoted = "\n".join(f"> {line}" if line else ">" for line in text.splitlines() or [""])
    return quoted


def _is_idle_poll(entry: dict) -> bool:
    """장애가 없을 때 반복되는 폴링 요청과 'no_incident' 응답."""
    return entry.get("kind") in ("poll", "poll_reply")


def convert(paths, include_polls: bool = False, rubric: dict | None = None, summary: bool = True) -> str:
    entries = merge(load(paths))
    out = ["# A2A 대화 기록", ""]
    if not entries:
        return "\n".join([*out, "기록이 없습니다.", ""])

    first, last = _time(entries[0]), _time(entries[-1])
    agents = sorted({NAMES.get(e.get("agent"), e.get("agent")) for e in entries if e.get("agent")})
    messages = [e for e in entries if e.get("direction")]  # llm_usage, incident 같은 이벤트는 메시지가 아니다
    polls = [e for e in messages if _is_idle_poll(e)]
    asked = sum(1 for e in polls if e.get("kind") == "poll")
    out += [
        f"- 기간: {first} ~ {last}",
        f"- 참여: {', '.join(agents)}",
        f"- 메시지: {len(messages)}개 (폴링 {len(polls)}개 포함)",
        f"- guard 이벤트: {sum(1 for e in entries if e.get('event') == 'guard')}개",
        "",
    ]

    if summary:
        out += a2a_summary.render(a2a_summary.summarize(entries, rubric))

    conversations: dict[str, list[dict]] = defaultdict(list)
    order: list[str] = []
    for entry in entries:
        if not include_polls and (_is_idle_poll(entry) or entry.get("conversation_id") == "poll"):
            continue
        key = entry.get("context_id") or entry.get("conversation_id") or "(대화 없음)"
        if key not in conversations:
            order.append(key)
        conversations[key].append(entry)

    for number, key in enumerate(order, 1):
        out += [f"## 대화 {number} `{key}`", ""]
        turn = 0
        for entry in conversations[key]:
            if entry.get("event") == "guard":
                out += [
                    f"**⚠ guard** `{_time(entry)}` {entry.get('action')}: `{entry.get('reason')}` — {entry.get('detail', '')}",
                    "",
                ]
                continue
            turn += 1
            sender, receiver = _speaker(entry)
            state = f" · 상태 `{entry['state']}`" if entry.get("state") else ""
            out += [f"### {turn}. {sender} → {receiver}  `{_time(entry)}`{state}", "", _body(entry.get("text", "")), ""]

    if polls:
        out += ["## 폴링", ""]
        if include_polls:
            out += [f"위 대화에 포함됨 (요청 {asked}회, 응답 {len(polls) - asked}회)", ""]
        else:
            out += [
                f"Fixer가 Watcher에게 열린 장애가 있는지 {asked}회 물었습니다. 장애가 없을 때의 반복 메시지라서 "
                "목록에서 뺐습니다 (`--include-polls`로 포함).",
                "",
            ]
    return "\n".join(out)
