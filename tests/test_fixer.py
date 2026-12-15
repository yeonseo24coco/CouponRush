import asyncio
import inspect
import json
import re
import subprocess
from pathlib import Path

import httpx
import pytest

from agents.common import protocol
from agents.common.a2a_log import A2ALog
from agents.common.guard import GuardConfig
from agents.common.llm import LLMReply, ToolCall
from agents.fixer import git_ops, prompts as fixer_prompts
from agents.fixer.a2a_client import WatcherClient
from agents.fixer.agent import run_fix
from agents.fixer.main import ConversationStopped, Fixer, FixerSettings
from agents.fixer.tools import Workspace
from agents.watcher import prompts as watcher_prompts
from agents.watcher.server import agent_card
from tests.test_watcher import TOKEN, FakeMCP, ScriptedLLM, build_app, stats, tracker_with_report

APP_MAIN = '''from fastapi import FastAPI

app = FastAPI()
COUNTER = 0


@app.get("/value")
def value():
    return {"value": COUNTER}
'''


def git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def origin(tmp_path):
    """main 브랜치가 있는 로컬 bare 저장소. 파일 구성은 실제 프로젝트와 비슷하다."""
    bare, seed = tmp_path / "origin.git", tmp_path / "seed"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    seed.mkdir()
    git(seed, "init", "-b", "main")
    files = {
        "app/main.py": APP_MAIN, "app/models.py": "class Model:\n    pass\n", "requirements.txt": "fastapi\n",
        "Dockerfile": "FROM python:3.12-slim\n", "docker-compose.yml": "services: {}\n",
        "README.md": "SECRET-README-NOTES\n", "docs/intended-bug.md": "SECRET-DOC-NOTES\n",
        ".env": "TOKEN=hunter2hunter2\n", "load/test.js": "// k6\n",
    }
    for name, text in files.items():
        path = seed / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git(seed, "add", "-f", "-A")
    git(seed, "commit", "-m", "init")
    git(seed, "remote", "add", "origin", str(bare))
    git(seed, "push", "origin", "main")
    return bare


@pytest.fixture
def work(origin, tmp_path):
    dest = tmp_path / "work"
    git_ops.clone(str(origin), dest, "main")
    return dest


# ---- Workspace: 접근 범위 -------------------------------------------------------------


def test_list_files_only_shows_the_allowed_top_level(work):
    ws = Workspace(work)
    listing = ws.call("list_files", {"path": "."}).splitlines()
    assert sorted(listing) == ["Dockerfile", "app/", "docker-compose.yml", "requirements.txt"]
    assert "app/main.py" in ws.call("list_files", {"path": "app"})


@pytest.mark.parametrize(
    "path",
    ["README.md", "docs/intended-bug.md", ".env", ".git/config", "load/test.js", "../outside.txt", "app/../README.md",
     "C:/Windows/win.ini", "/etc/passwd", "app\\..\\README.md"],
)
def test_read_is_denied_outside_the_allowed_files(work, path):
    output = Workspace(work).call("read_file", {"path": path})
    assert output.startswith("error:") and "SECRET" not in output and "hunter2" not in output


def test_search_never_reaches_denied_files(work):
    ws = Workspace(work)
    assert "SECRET" not in ws.call("search", {"pattern": "SECRET", "path": "app"})
    assert ws.call("search", {"pattern": "SECRET", "path": "docs"}).startswith("error:")
    assert ws.call("search", {"pattern": "SECRET", "path": "."}).startswith("error:")
    assert "app/main.py" in ws.call("search", {"pattern": "COUNTER"})


@pytest.mark.parametrize("path", ["README.md", "docs/x.md", "../x.py", ".env", "app"])
def test_write_is_only_allowed_inside_app(work, path):
    ws = Workspace(work)
    assert ws.call("replace_in_file", {"path": path, "old": "FROM", "new": "X"}).startswith("error:")
    assert ws.call("create_file", {"path": path + ".new" if path != "app" else "app", "content": "x"}).startswith("error:")
    assert git_ops.changed_files(work) == []


def test_edit_rules(work):
    ws = Workspace(work)
    assert ws.call("replace_in_file", {"path": "app/main.py", "old": "COUNTER", "new": "X"}).startswith("error:"), "여러 번 나오면 거절"
    assert ws.call("replace_in_file", {"path": "app/main.py", "old": "missing text", "new": "X"}).startswith("error:")
    assert ws.call("replace_in_file", {"path": "app/main.py", "old": "COUNTER = 0", "new": "COUNTER = 1"}) == "updated app/main.py"
    assert ws.call("create_file", {"path": "app/migrations/0001_x.sql", "content": "SELECT 1;\n"}) == "created app/migrations/0001_x.sql"
    assert ws.call("create_file", {"path": "app/main.py", "content": "x"}).startswith("error:")
    assert git_ops.changed_files(work) == ["app/main.py", "app/migrations/0001_x.sql"]
    assert "COUNTER = 1" in ws.call("show_diff", {})
    assert ws.call("run_checks", {}) == "syntax ok"
    (work / "app" / "broken.py").write_text("def (:\n", encoding="utf-8")
    assert ws.call("run_checks", {}).startswith("syntax errors")


def test_unknown_tools_and_bad_arguments_are_reported(work):
    ws = Workspace(work)
    assert ws.call("rm_rf", {}).startswith("error: unknown tool")
    assert ws.call("read_file", {"wrong": 1}).startswith("error: bad arguments")
    assert ws.call("search", {"pattern": "("}).startswith("error: invalid regex")


def test_read_file_pages_long_files(work):
    (work / "app" / "big.py").write_text("\n".join(f"x{n} = {n}" for n in range(1000)), encoding="utf-8")
    output = Workspace(work).call("read_file", {"path": "app/big.py"})
    assert "[showing lines 1-400 of 1000]" in output and "x399" in output and "x400" not in output


# ---- 공정성: 지침에 수정 방법이 없다 ----------------------------------------------------------


FORBIDDEN_HINTS = [
    "원자", "atomic", "unique", "유니크", "for update", "락", "lock", "on conflict", "constraint", "제약", "격리",
    "serializ", "returning", "where remaining", "advisory", "idempot", "mutex", "트랜잭션", "transaction",
    "race", "경쟁", "동시성", "concurren", "select ... ", "upsert",
]


def test_agent_prompts_contain_no_fix_hints():
    sample = fixer_prompts.fix_user_message({"summary": "x"}, {"verdict": "still_failing"})
    texts = {
        "FIX_SYSTEM": fixer_prompts.FIX_SYSTEM,
        "fix_user_message": sample,
        "REPORT_SYSTEM": watcher_prompts.REPORT_SYSTEM,
        "VERIFY_SYSTEM": watcher_prompts.VERIFY_SYSTEM,
    }
    for name, text in texts.items():
        lowered = text.lower()
        found = [word for word in FORBIDDEN_HINTS if word in lowered]
        assert not found, f"{name} mentions {found}"


def test_tool_descriptions_contain_no_fix_hints():
    from agents.fixer.tools import TOOL_SPECS
    from agents.watcher.zabbix_mcp import TOOL_SPECS as WATCHER_SPECS

    text = json.dumps([*TOOL_SPECS, *WATCHER_SPECS], ensure_ascii=False).lower()
    assert not [word for word in FORBIDDEN_HINTS if word in text]


def test_repo_files_the_fixer_can_read_have_no_cause_explanations():
    root = Path(__file__).resolve().parent.parent
    words = ["일부러", "의도적", "버그", "유니크 제약", "덮어쓴", "동시성", "FOR UPDATE", "원자적"]
    for name in ["app", "requirements.txt", "Dockerfile", "docker-compose.yml"]:
        path = root / name
        files = [path] if path.is_file() else [p for p in path.rglob("*") if p.is_file() and "__pycache__" not in p.parts]
        for file in files:
            text = file.read_text(encoding="utf-8", errors="ignore")
            assert not [w for w in words if w in text], f"{file} reveals the cause"


# ---- git ----------------------------------------------------------------------------------


def test_branch_names_are_restricted():
    for bad in ["main", "master", "fixer", "fixer/", "fixer/UPPER", "release/x", "fixer/a b", "fixer/..", "../x"]:
        with pytest.raises(git_ops.GitError):
            git_ops.check_branch_name(bad)
    assert git_ops.check_branch_name("fixer/inc-1-a1-120000") == "fixer/inc-1-a1-120000"


def test_push_only_sends_a_fixer_branch_and_leaves_main_alone(work, origin):
    main_before = git(origin, "rev-parse", "main").strip()
    git_ops.create_branch(work, "fixer/test-1")
    (work / "app" / "main.py").write_text(APP_MAIN + "# change\n", encoding="utf-8")
    sha = git_ops.commit(work, "fix: test")
    git_ops.push(work, "fixer/test-1")
    assert git(origin, "rev-parse", "fixer/test-1").strip() == sha
    assert git(origin, "rev-parse", "main").strip() == main_before
    assert "Fixer Agent" in git(origin, "log", "-1", "--format=%an", "fixer/test-1")
    with pytest.raises(git_ops.GitError):
        git_ops.push(work, "main")
    git(work, "checkout", "main")
    with pytest.raises(git_ops.GitError, match="checked out branch"):
        git_ops.push(work, "fixer/test-1")


def test_disallowed_changes_and_compare_url():
    assert git_ops.disallowed_changes(["app/a.py", "app/x/b.sql", "README.md", ".github/workflows/deploy.yml"]) == [
        "README.md", ".github/workflows/deploy.yml"]
    assert git_ops.compare_url("https://github.com/o/r.git", "main", "fixer/x") == "https://github.com/o/r/compare/main...fixer/x?expand=1"


# ---- 수정 루프 (가짜 LLM) ---------------------------------------------------------------------


def reply(*calls, content=""):
    return LLMReply(content=content, tool_calls=list(calls), message={"role": "assistant", "content": content})


def call(name, **arguments):
    return ToolCall(f"id-{name}", name, arguments)


def good_script():
    return [
        reply(call("list_files", path=".")),
        reply(call("read_file", path="app/main.py")),
        reply(call("replace_in_file", path="app/main.py", old="COUNTER = 0", new="COUNTER = 1")),
        reply(call("run_checks"), call("show_diff")),
        reply(call("finish", root_cause="app/main.py:4 초기값", change_summary="COUNTER를 1로 바꿈")),
    ]


def test_run_fix_produces_a_usable_result(work):
    llm = ScriptedLLM(good_script())
    result = asyncio.run(run_fix({"summary": "증상"}, Workspace(work), llm))
    assert result.usable and result.files == ["app/main.py"] and result.rounds == 5
    assert "COUNTER = 1" in result.diff and result.root_cause.startswith("app/main.py")
    sent_to_llm = json.dumps(llm.seen_messages[0][0], ensure_ascii=False)
    assert "증상" in sent_to_llm and "SECRET" not in sent_to_llm


def test_run_fix_reports_no_changes(work):
    result = asyncio.run(run_fix({}, Workspace(work), ScriptedLLM([
        reply(call("finish", root_cause="모르겠음", change_summary="변경 없음"))])))
    assert not result.usable and result.stopped_reason == "no_changes"


def test_run_fix_gives_up_when_the_model_stops_calling_tools(work):
    llm = ScriptedLLM([LLMReply(content="생각 중", message={"role": "assistant", "content": "생각 중"})] * 4)
    result = asyncio.run(run_fix({}, Workspace(work), llm))
    assert result.stopped_reason == "model_stopped_without_finish" and not result.usable


def test_run_fix_stops_at_the_round_limit(work):
    llm = ScriptedLLM([reply(call("list_files", path="."))] * 5)
    result = asyncio.run(run_fix({}, Workspace(work), llm, max_rounds=3))
    assert result.stopped_reason == "max_rounds (3)" and result.rounds == 3


def test_run_fix_requires_both_finish_fields(work):
    llm = ScriptedLLM([reply(call("finish", root_cause="x", change_summary="")), reply(call("finish", root_cause="x", change_summary="y"))])
    result = asyncio.run(run_fix({}, Workspace(work), llm))
    assert result.finished is False or result.stopped_reason == "no_changes"


def test_run_fix_stops_when_the_llm_is_refused(work):
    from agents.common.guard import ConversationGuard
    from agents.common.llm import LLM
    from agents.common.config import LLMConfig
    from types import SimpleNamespace

    guard = ConversationGuard(GuardConfig(stop_file=str(work / "STOP"), token_budget=10), "c", environ={})
    guard.add_tokens(10)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace()))
    result = asyncio.run(run_fix({}, Workspace(work), LLM(LLMConfig("u", "m", "k", 10), guard, client)))
    assert result.stopped_reason.startswith("llm_stopped") and "token_budget" in result.stopped_reason


# ---- 처음부터 끝까지 (Watcher는 메모리 안, 저장소는 로컬) ------------------------------------------


class Human:
    """사람 대신 질문에 답한다. answers: 질문에 들어 있는 글자 -> 답."""

    def __init__(self, answers):
        self.answers, self.asked = answers, []

    def __call__(self, prompt):
        self.asked.append(prompt)
        for needle, answer in self.answers.items():
            if needle in prompt:
                return answer
        return "n"


def setup_fixer(tmp_path, origin, human, *, mcp=None, script=None, guard_overrides=None, watcher_guard=None, logs=None, narrator_replies=None, **settings_overrides):
    wdir = tmp_path / "watcher"
    wdir.mkdir()
    app, w_settings, tracker = build_app(
        wdir, mcp=mcp or FakeMCP([stats(100, 0, 0, "2099-01-01T00:00:00+00:00")]), tracker=tracker_with_report(),
        logs=logs, narrator_replies=narrator_replies, **(watcher_guard or {})
    )
    log = A2ALog(tmp_path / "fixer-a2a.jsonl", "fixer")
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://watcher.test",
                             headers={"Authorization": f"Bearer {TOKEN}"})
    watcher = WatcherClient("http://watcher.test", TOKEN, log, http=http)
    settings = FixerSettings(
        watcher_url="http://watcher.test", token=TOKEN, repo_url=str(origin), base_branch="main",
        workdir=str(tmp_path / "work"), poll_s=0, max_attempts=2, log_path=str(tmp_path / "fixer-a2a.jsonl"),
        **{"run_tests": False, **settings_overrides},  # 아래 시험 저장소에는 tests/app이 없다. 시험 관문은 tests/test_guardrails.py가 따로 확인한다
        guard_config=GuardConfig(**{"min_interval_s": 0, "max_per_minute": None, "owner_check_every": None,
                                    "stop_file": str(tmp_path / "STOP"), "token_budget": 500_000, **(guard_overrides or {})}),
    )
    llm = ScriptedLLM(script or good_script())
    said = []

    async def no_sleep(_):
        return None

    fixer = Fixer(settings, watcher, lambda guard: llm, log, ask=human, say=said.append, sleep=no_sleep, environ={})
    return fixer, watcher, said, w_settings, wdir


def connect(watcher, w_settings):
    return watcher.connect(agent=agent_card(w_settings))


def read_log(path):
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()]


def test_end_to_end_incident_to_verified_fix(tmp_path, origin):
    main_before = git(origin, "rev-parse", "main").strip()
    human = Human({"push할까요": "y", "Enter": ""})
    fixer, watcher, said, w_settings, wdir = setup_fixer(tmp_path, origin, human)

    async def go():
        await connect(watcher, w_settings)
        handled = await fixer.poll_once()
        again = await fixer.poll_once()
        await watcher.close()
        return handled, again

    handled, again = asyncio.run(go())
    assert handled is True and again is False, "이미 본 장애는 다시 처리하지 않는다"
    assert len(fixer.seen) == 1

    branches = git(origin, "branch", "--list", "fixer/*").split()
    assert len(branches) == 1 and git(origin, "rev-parse", "main").strip() == main_before
    assert "compare/main..." in "\n".join(said) and "해결됐습니다" in "\n".join(said)
    assert any("push할까요" in q for q in human.asked)

    fixer_log = read_log(tmp_path / "fixer-a2a.jsonl")
    types = [protocol.decode(e["text"])["type"] for e in fixer_log if e.get("direction") and protocol.decode(e["text"])]
    # 맨 끝의 ack는 [END]를 받았다는 응답이다. [END] 자체는 JSON이 아닌 문장이라 목록에 없다.
    assert types == ["poll", "incident_report", "fix_proposal", "ack", "verify_request", "verify_result", "ack", "poll", "no_incident"]
    assert any("[END]" in e.get("text", "") for e in fixer_log)
    watcher_log = read_log(wdir / "a2a.jsonl")
    assert any('"verdict": "resolved"' in e.get("text", "") for e in watcher_log)


def test_declining_the_push_sends_nothing_and_pushes_nothing(tmp_path, origin):
    human = Human({"push할까요": "n"})
    fixer, watcher, said, w_settings, wdir = setup_fixer(tmp_path, origin, human)

    async def go():
        await connect(watcher, w_settings)
        await fixer.poll_once()
        await watcher.close()

    asyncio.run(go())
    assert git(origin, "branch", "--list", "fixer/*").strip() == ""
    assert "push_declined" in "\n".join(said)
    texts = [e.get("text", "") for e in read_log(tmp_path / "fixer-a2a.jsonl")]
    assert not any("fix_proposal" in t for t in texts)


def test_a_failed_verification_asks_before_retrying(tmp_path, origin):
    bad = FakeMCP([stats(848, 1, 0, "2099-01-01T00:00:00+00:00")], problems=[{"name": "Coupon over-issued"}])
    human = Human({"push할까요": "y", "Enter": "", "다시 시도할까요": "n"})
    fixer, watcher, said, w_settings, _ = setup_fixer(tmp_path, origin, human, mcp=bad)

    async def go():
        await connect(watcher, w_settings)
        await fixer.poll_once()
        await watcher.close()

    asyncio.run(go())
    output = "\n".join(said)
    assert "still_failing" in output and "not_resolved" in output
    assert any("다시 시도할까요" in q for q in human.asked)
    assert any("[END]" in e.get("text", "") for e in read_log(tmp_path / "fixer-a2a.jsonl"))


def test_a_second_attempt_gets_the_verdict_as_feedback(tmp_path, origin):
    bad = FakeMCP([stats(848, 1, 0, "2099-01-01T00:00:00+00:00")], problems=[{"name": "Coupon over-issued"}])
    second = [
        reply(call("replace_in_file", path="app/main.py", old="COUNTER = 0", new="COUNTER = 2")),
        reply(call("finish", root_cause="again", change_summary="두 번째")),
    ]
    human = Human({"push할까요": "y", "Enter": "", "다시 시도할까요": "y"})
    fixer, watcher, said, w_settings, _ = setup_fixer(tmp_path, origin, human, mcp=bad, script=good_script() + second)

    async def go():
        await connect(watcher, w_settings)
        await fixer.poll_once()
        await watcher.close()

    asyncio.run(go())
    assert len(git(origin, "branch", "--list", "fixer/*").split()) == 2
    llm_messages = fixer.make_llm(None).seen_messages
    assert any("재시험한 결과" in json.dumps(m, ensure_ascii=False) for m, _ in llm_messages[5:6]), "두 번째 시도에는 판정 결과가 들어 있다"


def test_owner_check_in_the_fixer_can_stop_the_conversation(tmp_path, origin):
    human = Human({"push할까요": "y", "계속할까요": "n"})
    fixer, watcher, said, w_settings, _ = setup_fixer(tmp_path, origin, human, guard_overrides={"owner_check_every": 2})

    async def go():
        await connect(watcher, w_settings)
        await fixer.poll_once()
        await watcher.close()

    asyncio.run(go())
    assert any("계속할까요" in q for q in human.asked)
    assert "owner_declined" in "\n".join(said)


def test_stop_file_ends_the_fixer(tmp_path, origin):
    fixer, watcher, said, w_settings, _ = setup_fixer(tmp_path, origin, Human({}))
    (tmp_path / "STOP").write_text("")

    async def go():
        await connect(watcher, w_settings)
        try:
            await fixer.poll_once()
        finally:
            await watcher.close()

    with pytest.raises(SystemExit, match="emergency_stop"):
        asyncio.run(go())


def test_a_diff_outside_app_is_refused(tmp_path, origin, monkeypatch):
    """수정 루프를 마친 뒤에 app/ 밖이 바뀌어도, 승인을 묻기 전의 관문이 독립적으로 막는다."""
    import agents.fixer.main as fixer_main

    script = [
        reply(call("replace_in_file", path="app/main.py", old="COUNTER = 0", new="COUNTER = 1")),
        reply(call("finish", root_cause="x", change_summary="y")),
    ]
    human = Human({"push할까요": "y"})
    fixer, watcher, said, w_settings, _ = setup_fixer(tmp_path, origin, human, script=script)
    real_run_fix = fixer_main.run_fix

    async def tainting_run_fix(report, workspace, *args, **kwargs):
        result = await real_run_fix(report, workspace, *args, **kwargs)
        (workspace.root / "README.md").write_text("tampered\n", encoding="utf-8")  # 루프가 끝난 뒤의 변조
        return result

    monkeypatch.setattr(fixer_main, "run_fix", tainting_run_fix)

    async def go():
        await connect(watcher, w_settings)
        await fixer.poll_once()
        await watcher.close()

    asyncio.run(go())
    assert "forbidden_files" in "\n".join(said) and "README.md" in "\n".join(said)
    assert git(origin, "branch", "--list", "fixer/*").strip() == ""
    assert not any("push할까요" in q for q in human.asked), "관문에서 걸렸으므로 승인을 묻지도 않는다"
