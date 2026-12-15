"""A2A 로그에서 협업 평가 지표를 계산한다 (감지→진단 시간, 턴 수, 토큰, guard 발동, 진단 정확도).

모든 값은 로그에 실제로 있는 항목에서만 계산한다. 없는 항목은 None으로 두고 지어내지 않는다.
"""

import json
from collections import Counter, defaultdict
from datetime import datetime
from typing import Any

from agents.common import protocol

IDLE_KINDS = ("poll", "poll_reply")


def _parse_time(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def _message(entry: dict) -> dict | None:
    return protocol.decode(entry.get("text", ""))


def _seconds(start: datetime | None, end: datetime | None) -> float | None:
    if start is None or end is None:
        return None
    return round((end - start).total_seconds(), 1)


# ---- 진단 정확도 -----------------------------------------------------------------------------------


def score_diagnosis(text: str, rubric: dict) -> dict[str, Any]:
    """Fixer가 쓴 원인 설명을 채점표와 대조해 원인별 예비 점수(0, 1, 2)를 매긴다."""
    lowered = (text or "").lower()
    results = []
    for cause in rubric.get("causes", []):
        groups = cause.get("mechanism", [])
        matched_groups = [[k for k in group if k.lower() in lowered] for group in groups]
        groups_hit = sum(1 for hits in matched_groups if hits)
        location_hits = [k for k in cause.get("location", []) if k.lower() in lowered]
        if groups and groups_hit == len(groups) and location_hits:
            score = 2
        elif location_hits or groups_hit:
            score = 1
        else:
            score = 0
        results.append({
            "id": cause.get("id"),
            "title": cause.get("title"),
            "score": score,
            "mechanism_groups_hit": f"{groups_hit}/{len(groups)}",
            "matched": sorted({k for hits in matched_groups for k in hits} | set(location_hits)),
        })
    return {"causes": results, "total": sum(r["score"] for r in results), "max": 2 * len(results)}


# ---- 요약 -------------------------------------------------------------------------------------------


def summarize(entries: list[dict], rubric: dict | None = None) -> dict[str, Any]:
    """병합된 로그 항목으로 평가 지표를 계산한다 (a2a_markdown.merge의 결과)."""
    messages = [e for e in entries if e.get("direction") and e.get("kind") not in IDLE_KINDS]
    decoded = [(e, _message(e)) for e in messages]

    def first(kind, predicate=lambda m: True):
        for entry, message in decoded:
            if message and message["type"] == kind and predicate(message):
                return entry, message
        return None, None

    report_entry, report = first("incident_report")
    proposal_entry, _ = first("fix_proposal")
    verified_entry, verified = first("verify_result", lambda m: m.get("resolved") is True)
    last_verify = next(((e, m) for e, m in reversed(decoded) if m and m["type"] == "verify_result"), (None, None))

    # 감지 시각: Zabbix가 기록한 Problem 시작 시각을 우선하고, 없으면 Watcher가 장애를 연 시각을 쓴다.
    problem_times = [_parse_time(p.get("since")) for p in (report or {}).get("active_problems", [])]
    opened = next((_parse_time(e.get("time")) for e in entries if e.get("event") == "incident" and e.get("action") == "opened"), None)
    detected = min((t for t in problem_times if t), default=None) or opened
    t_report, t_diagnosis, t_resolved = (
        _parse_time(e.get("time")) if e else None for e in (report_entry, proposal_entry, verified_entry)
    )
    timing = {
        "detected_at": detected.isoformat() if detected else None,
        "detected_source": "zabbix_problem" if any(problem_times) else ("watcher_incident" if opened else None),
        "detect_to_report_s": _seconds(detected, t_report),
        "report_to_diagnosis_s": _seconds(t_report, t_diagnosis),
        "detect_to_diagnosis_s": _seconds(detected, t_diagnosis),
        "detect_to_resolved_s": _seconds(detected, t_resolved),
    }

    turns_by_context: dict[str, int] = defaultdict(int)
    for entry in messages:
        turns_by_context[entry.get("context_id") or "(대화 없음)"] += 1

    tokens: dict[tuple, dict[str, int]] = defaultdict(lambda: {"prompt": 0, "completion": 0, "calls": 0})
    for entry in entries:
        if entry.get("event") == "llm_usage":
            bucket = tokens[(entry.get("agent", "?"), entry.get("model", "?"))]
            bucket["prompt"] += int(entry.get("prompt_tokens") or 0)
            bucket["completion"] += int(entry.get("completion_tokens") or 0)
            bucket["calls"] += 1
    token_rows = [{"agent": a, "model": m, **v, "total": v["prompt"] + v["completion"]} for (a, m), v in sorted(tokens.items())]

    guard = Counter((e.get("agent", "?"), e.get("action", "?"), e.get("reason", "?")) for e in entries if e.get("event") == "guard")
    guard_rows = [{"agent": a, "action": ac, "reason": r, "count": n} for (a, ac, r), n in sorted(guard.items())]

    attempts = sum(1 for _, m in decoded if m and m["type"] == "fix_proposal")
    diagnoses = [m.get("root_cause", "") for _, m in decoded if m and m["type"] == "fix_proposal"]
    accuracy = None
    if rubric:
        scored = [score_diagnosis(text, rubric) for text in diagnoses]
        accuracy = {
            "first": scored[0] if scored else None,
            "best": max(scored, key=lambda s: s["total"]) if scored else None,
            "root_causes": diagnoses,
        }

    return {
        "timing": timing,
        "turns": {"total": sum(turns_by_context.values()), "by_conversation": dict(turns_by_context)},
        "questions_asked": sum(1 for _, m in decoded if m and m["type"] == "question"),
        "tokens": {"rows": token_rows, "total": sum(r["total"] for r in token_rows)},
        "guard": {
            "rows": guard_rows,
            "stops": sum(r["count"] for r in guard_rows if r["action"] == "stop"),
            "normal_ends": sum(r["count"] for r in guard_rows if r["reason"] == "end_signal"),  # [END]로 끝낸 정상 종료
            "abnormal_stops": sum(r["count"] for r in guard_rows if r["action"] == "stop" and r["reason"] != "end_signal"),
            "total": sum(r["count"] for r in guard_rows),
        },
        "outcome": {
            "fix_attempts": attempts,
            "final_verdict": last_verify[1].get("verdict") if last_verify[1] else None,
            "resolved": bool(verified),
        },
        "diagnosis_accuracy": accuracy,
    }


# ---- 표시 ---------------------------------------------------------------------------------------------


def _duration(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    minutes, rest = divmod(int(round(seconds)), 60)
    return f"{minutes}분 {rest}초" if minutes else f"{rest}초"


def _local(value: str | None) -> str:
    parsed = _parse_time(value)
    return parsed.astimezone().strftime("%H:%M:%S") if parsed else "-"


def render(summary: dict[str, Any]) -> list[str]:
    timing, turns, tokens, guard, outcome = (summary[k] for k in ("timing", "turns", "tokens", "guard", "outcome"))
    out = ["## 협업 요약", ""]

    out += ["| 항목 | 값 |", "|---|---|"]
    source = {"zabbix_problem": "Zabbix Problem 시작", "watcher_incident": "Watcher가 장애를 연 시각"}.get(timing["detected_source"], "-")
    out += [
        f"| 감지 시각 ({source}) | {_local(timing['detected_at'])} |",
        f"| 감지 → 보고 전달 | {_duration(timing['detect_to_report_s'])} |",
        f"| 보고 → 진단 (Fixer의 `fix_proposal`) | {_duration(timing['report_to_diagnosis_s'])} |",
        f"| **감지 → 진단** | **{_duration(timing['detect_to_diagnosis_s'])}** |",
        f"| 감지 → 해결 확인 | {_duration(timing['detect_to_resolved_s'])} |",
        f"| 수정 시도 횟수 | {outcome['fix_attempts']} |",
        f"| 최종 판정 | {outcome['final_verdict'] or '-'} |",
        f"| Fixer가 Watcher에게 한 질문 | {summary['questions_asked']} |",
        f"| 턴 수 (폴링 제외, 전체) | {turns['total']} |",
        f"| 토큰 합계 | {tokens['total']:,} |",
        f"| guard 발동 | {guard['total']}회 (비정상 중단 {guard['abnormal_stops']}회, 정상 종료 `[END]` {guard['normal_ends']}회) |",
        "",
    ]

    if turns["by_conversation"]:
        out += ["### 대화별 턴 수", "", "| 대화 | 턴 |", "|---|---|"]
        out += [f"| `{k}` | {v} |" for k, v in turns["by_conversation"].items()]
        out.append("")

    out += ["### 토큰", ""]
    if tokens["rows"]:
        out += ["| Agent | 모델 | 호출 | 입력 | 출력 | 합계 |", "|---|---|---|---|---|---|"]
        out += [f"| {r['agent']} | `{r['model']}` | {r['calls']} | {r['prompt']:,} | {r['completion']:,} | {r['total']:,} |" for r in tokens["rows"]]
    else:
        out.append("토큰 사용 기록(`llm_usage`)이 없습니다.")
    out.append("")

    out += ["### guard 발동", ""]
    if guard["rows"]:
        out += ["| Agent | 동작 | 이유 | 횟수 |", "|---|---|---|---|"]
        out += [f"| {r['agent']} | {r['action']} | `{r['reason']}` | {r['count']} |" for r in guard["rows"]]
    else:
        out.append("guard가 발동한 기록이 없습니다.")
    out.append("")

    accuracy = summary["diagnosis_accuracy"]
    out += ["### 진단 정확도 (예비 점수)", ""]
    if accuracy is None:
        out.append("채점표(`--rubric`)가 없어 계산하지 않았습니다.")
    elif accuracy["first"] is None:
        out.append("Fixer의 진단(`fix_proposal`)이 로그에 없습니다.")
    else:
        out += ["키워드 대조로 계산한 **예비 점수**입니다. 최종 점수는 사람이 `docs/intended-bug.md`와 대조해 정합니다.", "",
                "| 원인 | 첫 진단 | 가장 높은 진단 | 일치한 키워드 (첫 진단) |", "|---|---|---|---|"]
        for first, best in zip(accuracy["first"]["causes"], accuracy["best"]["causes"], strict=False):
            out.append(f"| {first['title']} | {first['score']}/2 | {best['score']}/2 | {', '.join(first['matched']) or '-'} |")
        out += ["", f"합계: 첫 진단 **{accuracy['first']['total']}/{accuracy['first']['max']}**, "
                    f"가장 높은 진단 {accuracy['best']['total']}/{accuracy['best']['max']}", ""]
        for number, text in enumerate(accuracy["root_causes"], 1):
            out += [f"{number}번째 진단 원문:", "", f"> {text}", ""]
    return out
