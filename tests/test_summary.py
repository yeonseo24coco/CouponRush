import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agents.common import a2a_summary
from agents.common.a2a_markdown import convert, load, merge

ROOT = Path(__file__).resolve().parent.parent
RUBRIC = json.loads((ROOT / "docs" / "diagnosis-rubric.json").read_text(encoding="utf-8"))
T0 = datetime(2026, 12, 15, 6, 27, 31, tzinfo=timezone.utc)  # Zabbix Problem 시작


def at(seconds):
    return (T0 + timedelta(seconds=seconds)).isoformat()


def message(agent, direction, seconds, body, context="c1", message_id=None, kind="message", **extra):
    text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
    return {"time": at(seconds), "agent": agent, "direction": direction, "context_id": context, "kind": kind,
            "message_id": message_id or f"m{seconds}", "text": text, **extra}


GOOD = ("app/routers/events.py의 issue_coupon이 remaining_quantity를 읽어서 파이썬에서 1을 빼고 저장한다. "
        "동시에 들어온 여러 요청이 같은 값을 읽고 각자 덮어써서 초과 발급된다. 같은 user_id도 이미 발급 여부를 조회한 뒤 "
        "insert 하기 전에 다른 요청이 끼어들어(race) 중복 발급이 생긴다.")
VAGUE = "issue_coupon 함수가 이상하다."


def full_incident():
    return [
        {"time": at(5), "agent": "watcher", "event": "incident", "action": "opened", "incident": "inc-1#1"},
        message("watcher", "out", 75, {"type": "incident_report", "incident_id": "inc-1#1", "summary": "초과 발급",
                                      "active_problems": [{"name": "Coupon over-issued", "severity": "high", "since": at(0)}]}),
        message("fixer", "out", 95, {"type": "question", "incident_id": "inc-1#1", "question": "5xx는 몇 건인가요?"}),
        message("watcher", "out", 100, {"type": "answer", "incident_id": "inc-1#1", "question": "5xx는 몇 건인가요?", "answer": "17건"}),
        message("fixer", "out", 300, {"type": "fix_proposal", "incident_id": "inc-1#1", "branch": "fixer/x", "root_cause": GOOD}),
        message("watcher", "out", 301, {"type": "ack", "note": "ok"}),
        message("fixer", "out", 600, {"type": "verify_request", "incident_id": "inc-1#1"}),
        message("watcher", "out", 640, {"type": "verify_result", "incident_id": "inc-1#1", "verdict": "resolved", "resolved": True}),
        message("fixer", "out", 641, "수정이 확인됐습니다 [END]"),
        # 폴링은 턴 수에 넣지 않는다
        message("fixer", "out", 30, {"type": "poll", "seen": []}, context="p1", kind="poll"),
        message("watcher", "out", 31, {"type": "no_incident"}, context="p1", kind="poll_reply"),
        {"time": at(200), "agent": "fixer", "event": "llm_usage", "context_id": "c1", "model": "claude-sonnet-5-5", "prompt_tokens": 100000, "completion_tokens": 8000},
        {"time": at(210), "agent": "fixer", "event": "llm_usage", "context_id": "c1", "model": "claude-sonnet-5-5", "prompt_tokens": 60000, "completion_tokens": 2000},
        {"time": at(60), "agent": "watcher", "event": "llm_usage", "context_id": "report", "model": "claude-haiku-5-5", "prompt_tokens": 5000, "completion_tokens": 600},
        {"time": at(90), "agent": "fixer", "event": "guard", "action": "wait", "reason": "min_interval", "context_id": "c1"},
        {"time": at(641), "agent": "fixer", "event": "guard", "action": "stop", "reason": "end_signal", "context_id": "c1"},
        {"time": at(641), "agent": "watcher", "event": "guard", "action": "stop", "reason": "end_signal", "context_id": "c1"},
    ]


def summary_of(entries, rubric=RUBRIC):
    return a2a_summary.summarize(entries, rubric)


def test_timing_uses_the_zabbix_problem_start_as_the_detection_time():
    timing = summary_of(full_incident())["timing"]
    assert timing["detected_source"] == "zabbix_problem" and timing["detected_at"] == T0.isoformat()
    assert timing["detect_to_report_s"] == 75 and timing["report_to_diagnosis_s"] == 225
    assert timing["detect_to_diagnosis_s"] == 300 and timing["detect_to_resolved_s"] == 640


def test_detection_falls_back_to_the_watcher_incident_event():
    entries = [e for e in full_incident() if e.get("event") != "incident"]
    for e in entries:
        if '"active_problems"' in e.get("text", ""):
            report = json.loads(e["text"]); report.pop("active_problems"); e["text"] = json.dumps(report)
    assert summary_of(entries)["timing"]["detected_source"] is None
    entries.append({"time": at(5), "agent": "watcher", "event": "incident", "action": "opened"})
    timing = summary_of(entries)["timing"]
    assert timing["detected_source"] == "watcher_incident" and timing["detect_to_diagnosis_s"] == 295


def test_turns_exclude_polls_and_are_counted_per_conversation():
    turns = summary_of(full_incident())["turns"]
    assert turns["total"] == 8 and turns["by_conversation"] == {"c1": 8}
    assert summary_of(full_incident())["questions_asked"] == 1


def test_tokens_are_summed_per_agent_and_model():
    tokens = summary_of(full_incident())["tokens"]
    rows = {(r["agent"], r["model"]): r for r in tokens["rows"]}
    assert rows[("fixer", "claude-sonnet-5-5")] == {"agent": "fixer", "model": "claude-sonnet-5-5", "prompt": 160000,
                                                    "completion": 10000, "calls": 2, "total": 170000}
    assert rows[("watcher", "claude-haiku-5-5")]["total"] == 5600 and tokens["total"] == 175600


def test_guard_events_are_counted_by_reason():
    guard = summary_of(full_incident())["guard"]
    assert guard["total"] == 3 and guard["stops"] == 2
    assert guard["normal_ends"] == 2 and guard["abnormal_stops"] == 0
    assert {"agent": "fixer", "action": "wait", "reason": "min_interval", "count": 1} in guard["rows"]


def test_outcome():
    outcome = summary_of(full_incident())["outcome"]
    assert outcome == {"fix_attempts": 1, "final_verdict": "resolved", "resolved": True}


# ---- 진단 정확도 -----------------------------------------------------------------------------------------


def test_a_complete_diagnosis_scores_full_marks_on_both_causes():
    score = a2a_summary.score_diagnosis(GOOD, RUBRIC)
    assert [c["score"] for c in score["causes"]] == [2, 2] and score["total"] == 4 and score["max"] == 4


def test_a_vague_diagnosis_gets_partial_credit_for_naming_the_location_only():
    score = a2a_summary.score_diagnosis(VAGUE, RUBRIC)
    assert [c["score"] for c in score["causes"]] == [1, 1] and "issue_coupon" in score["causes"][0]["matched"]


def test_an_unrelated_diagnosis_scores_zero():
    score = a2a_summary.score_diagnosis("DB 커넥션 풀 크기가 너무 작다. Dockerfile의 워커 수를 줄이자.", RUBRIC)
    assert score["total"] == 0


def test_only_the_first_cause_explained():
    text = "events.py의 issue_coupon에서 remaining_quantity를 조회해 읽은 값에서 1을 빼 덮어쓰기 때문에, 동시에 온 여러 요청이 같은 값을 쓴다."
    score = a2a_summary.score_diagnosis(text, RUBRIC)
    assert score["causes"][0]["score"] == 2 and score["causes"][1]["score"] <= 1


def test_the_first_and_best_diagnosis_are_both_reported():
    entries = full_incident()
    entries.append(message("fixer", "out", 700, {"type": "fix_proposal", "incident_id": "inc-1#1", "branch": "fixer/y", "root_cause": GOOD}))
    entries[4]["text"] = json.dumps({"type": "fix_proposal", "incident_id": "inc-1#1", "root_cause": VAGUE})
    accuracy = summary_of(entries)["diagnosis_accuracy"]
    assert accuracy["first"]["total"] == 2 and accuracy["best"]["total"] == 4 and len(accuracy["root_causes"]) == 2


def test_no_rubric_means_no_score():
    assert summary_of(full_incident(), rubric=None)["diagnosis_accuracy"] is None


def test_the_rubric_file_has_two_causes_with_keywords():
    assert [c["id"] for c in RUBRIC["causes"]] == ["over_issue", "duplicate_issue"]
    assert all(c["mechanism"] and c["location"] for c in RUBRIC["causes"])


# ---- 대화록 맨 위의 요약 ---------------------------------------------------------------------------------------


@pytest.fixture
def log_files(tmp_path):
    entries = full_incident()
    watcher = [e for e in entries if e["agent"] == "watcher"]
    fixer = [e for e in entries if e["agent"] == "fixer"]
    for name, items in (("w.jsonl", watcher), ("f.jsonl", fixer)):
        (tmp_path / name).write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in items) + "\n", encoding="utf-8")
    return [tmp_path / "w.jsonl", tmp_path / "f.jsonl"]


def test_the_summary_is_at_the_top_of_the_transcript(log_files):
    markdown = convert(log_files, rubric=RUBRIC)
    assert markdown.index("## 협업 요약") < markdown.index("## 대화 1")
    assert markdown.index("# A2A 대화 기록") < markdown.index("## 협업 요약")
    for expected in ["**감지 → 진단** | **5분 0초**", "| 감지 → 해결 확인 | 10분 40초 |", "| 수정 시도 횟수 | 1 |", "| 최종 판정 | resolved |",
                     "| 토큰 합계 | 175,600 |", "guard 발동 | 3회 (비정상 중단 0회, 정상 종료 `[END]` 2회)", "| 턴 수 (폴링 제외, 전체) | 8 |", "합계: 첫 진단 **4/4**",
                     "| fixer | `claude-sonnet-5-5` | 2 | 160,000 | 10,000 | 170,000 |", "예비 점수"]:
        assert expected in markdown, expected


def test_the_header_counts_only_real_messages(log_files):
    markdown = convert(log_files, rubric=RUBRIC)
    assert "- 메시지: 10개 (폴링 2개 포함)" in markdown and "- guard 이벤트: 3개" in markdown


def test_the_summary_can_be_turned_off_and_still_degrades_without_data(log_files, tmp_path):
    assert "## 협업 요약" not in convert(log_files, summary=False)
    empty = tmp_path / "e.jsonl"
    empty.write_text(json.dumps(message("fixer", "out", 1, "안녕하세요 [END]")) + "\n", encoding="utf-8")
    markdown = convert([empty])
    assert "토큰 사용 기록(`llm_usage`)이 없습니다." in markdown and "채점표(`--rubric`)가 없어" in markdown
    assert "감지 → 진단** | **-**" in markdown


def test_the_command_line_script_uses_the_default_rubric(log_files, tmp_path):
    output = tmp_path / "out.md"
    result = subprocess.run([sys.executable, str(ROOT / "scripts" / "a2a_log_to_md.py"), *map(str, log_files), "-o", str(output)],
                            capture_output=True, text=True, encoding="utf-8")
    assert result.returncode == 0, result.stderr
    assert "합계: 첫 진단 **4/4**" in output.read_text(encoding="utf-8")
    no_rubric = subprocess.run([sys.executable, str(ROOT / "scripts" / "a2a_log_to_md.py"), *map(str, log_files), "--rubric", str(tmp_path / "none.json"), "-o", str(output)],
                               capture_output=True, text=True, encoding="utf-8")
    assert no_rubric.returncode == 0 and "계산하지 않았습니다" in output.read_text(encoding="utf-8")
