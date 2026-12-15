"""Fixer: 내 PC에서 실행한다. Watcher에게 주기적으로 묻고(폴링), 장애 보고를 받으면
코드를 읽어 원인을 찾아 고친 뒤, 사람의 승인을 받아 fixer/ 브랜치로 올린다.

  python -m agents.fixer.main            계속 폴링
  python -m agents.fixer.main --once     한 번만 묻고 끝냄

비상 정지: STOP 파일을 만들거나 KILL_SWITCH=1 환경변수를 켠다.
"""

import argparse
import asyncio
import os
import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from agents.common import protocol, schemas
from agents.common.redact import clean_line
from agents.common.a2a_log import A2ALog
from agents.common.config import LLMConfig, build_env, llm_config, setting
from agents.common.guard import Action, ConversationGuard, GuardConfig, human_approval, poll_config
from agents.common.llm import LLM
from agents.fixer import git_ops, secret_scan
from agents.fixer.a2a_client import Reply, WatcherClient
from agents.fixer.agent import format_watcher_answer, run_fix
from agents.fixer.tools import Workspace

MAX_DIFF_LINES = 160


class ConversationStopped(Exception):
    """이 대화를 더 이어가지 않는다 (이유는 로그에 이미 남았다)."""


@dataclass
class FixerSettings:
    watcher_url: str
    token: str
    repo_url: str
    base_branch: str
    workdir: str
    poll_s: float
    max_attempts: int
    log_path: str
    guard_config: GuardConfig
    max_questions: int = 3  # 시도당 ask_watcher 횟수. 0이면 Watcher에게 묻지 않는다
    max_diff_lines: int = git_ops.DEFAULT_MAX_DIFF_LINES  # 바뀐 줄 수(추가+삭제)가 이보다 많으면 중단
    run_tests: bool = True  # 승인을 묻기 전에 앱 단위 테스트(tests/app)를 통과해야 한다
    test_timeout_s: float = 300.0

    @classmethod
    def from_env(cls, env, llm_cfg: LLMConfig) -> "FixerSettings":
        token = setting(env, "FIXER", "WATCHER_TOKEN") or env.get("WATCHER_TOKEN") or ""
        if not token:
            raise SystemExit("WATCHER_TOKEN is required (same value as on the server)")
        repo_url = setting(env, "FIXER", "REPO_URL") or _origin_url()
        if not repo_url:
            raise SystemExit("FIXER_REPO_URL is required (no git remote 'origin' found)")
        return cls(
            watcher_url=setting(env, "FIXER", "WATCHER_URL", "http://localhost:9100"),
            token=token,
            repo_url=repo_url,
            base_branch=setting(env, "FIXER", "BASE_BRANCH", "main"),
            workdir=setting(env, "FIXER", "WORKDIR", ".fixer-work"),
            poll_s=float(setting(env, "FIXER", "POLL_S", "30")),
            max_attempts=int(setting(env, "FIXER", "MAX_ATTEMPTS", "2")),
            max_questions=max(0, int(setting(env, "FIXER", "MAX_QUESTIONS", "3"))),
            max_diff_lines=max(1, int(setting(env, "FIXER", "MAX_DIFF_LINES", str(git_ops.DEFAULT_MAX_DIFF_LINES)))),
            test_timeout_s=float(setting(env, "FIXER", "TEST_TIMEOUT_S", "300")),
            log_path=setting(env, "FIXER", "LOG_PATH", "logs/a2a.jsonl"),
            guard_config=GuardConfig.from_env(env, token_budget=llm_cfg.token_budget, task_timeout_s=float(env.get("GUARD_TASK_TIMEOUT_S") or 1800)),
        )


def _origin_url() -> str | None:
    try:
        return git_ops.run_git(["remote", "get-url", "origin"], ".").strip() or None
    except git_ops.GitError:
        return None


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "incident"


class Fixer:
    def __init__(
        self,
        settings: FixerSettings,
        watcher: WatcherClient,
        make_llm: Callable[[ConversationGuard], LLM],
        log: A2ALog,
        *,
        ask: Callable[[str], str] = input,
        say: Callable[[str], None] = print,
        sleep: Callable = asyncio.sleep,
        environ=None,
        clone: Callable = git_ops.clone,
    ):
        self.s, self.watcher, self.make_llm, self.log = settings, watcher, make_llm, log
        self.ask, self.say, self.sleep, self.clone = ask, say, sleep, clone
        self.environ = os.environ if environ is None else environ
        self.seen: list[str] = []
        self._rejected: set[int] = set()  # 이미 거부한 메시지(같은 것이 반복돼도 한 번만 알린다)
        self.poll_guard = ConversationGuard(
            poll_config(settings.guard_config), "poll", environ=self.environ, log=log.guard_logger()
        )

    # ---- 스키마 검사 ----------------------------------------------------------------------------

    def _reject(self, what: str, errors: list[str], text: str) -> None:
        """스키마에 맞지 않는 메시지를 거부한 사실을 화면과 로그에 남긴다. 메시지 내용은 모델에게 넘기지 않는다."""
        fingerprint = hash(text)
        if fingerprint in self._rejected:
            return
        self._rejected.add(fingerprint)
        self.log.write({"event": "schema_rejected", "side": "in", "what": what, "errors": [clean_line(e, 200) for e in errors]})
        self.say(f"[Fixer] Watcher의 {what}을(를) 거부했습니다 (형식이 맞지 않음): {clean_line(errors[0], 160)}")

    # ---- 사람 확인 -----------------------------------------------------------------

    def approve(self, question: str) -> bool:
        return human_approval(question, ask=self.ask, log=self.log.write)

    def _owner_gate(self, guard: ConversationGuard) -> None:
        while guard.owner_check_pending:
            approved = self.approve(f"대화가 {guard.turns}턴이 됐습니다. 계속할까요?")
            decision = guard.owner_decision(approved)
            if not approved:
                raise ConversationStopped(decision.reason.value if decision.reason else "owner_declined")

    # ---- 메시지 보내고 받기 (guard 적용) -------------------------------------------------

    async def _send(self, guard: ConversationGuard, context_id: str, text: str, expect: tuple[str, ...] = ()) -> Reply:
        """메시지를 보내고 답을 받는다. 답은 expect(또는 ack) 종류이고 스키마에 맞아야 하며, 아니면 대화를 중단한다."""
        for _ in range(8):
            decision = guard.before_send(text)
            if decision.action == Action.ALLOW:
                break
            if decision.action == Action.WAIT:
                await self.sleep(decision.wait_s)
            elif decision.action == Action.OWNER_CHECK:
                self._owner_gate(guard)
            else:
                raise ConversationStopped(decision.reason.value if decision.reason else "stopped")
        else:
            raise ConversationStopped("send_retries_exhausted")

        reply = await self.watcher.send(text, context_id)
        guard.after_send(text)
        _, errors = schemas.check(reply.text, (*expect, "ack"))
        if errors:
            self._reject("답", errors, reply.text)
            raise ConversationStopped(f"schema_rejected: {errors[0][:120]}")
        for _ in range(3):
            decision = guard.on_receive(reply.text)
            if decision.action == Action.OWNER_CHECK:
                self._owner_gate(guard)
                continue
            if decision.action == Action.STOP:
                raise ConversationStopped(decision.reason.value if decision.reason else "stopped")
            break
        if not reply.ok:
            raise ConversationStopped(f"watcher replied {reply.state}: {reply.text[:200]}")
        return reply

    async def _send_end(self, guard: ConversationGuard, context_id: str, note: str) -> None:
        """[END]는 guard 검사 없이 보낸다. 대화를 끝내는 메시지이기 때문이다."""
        text = f"{note} [END]"
        try:
            await self.watcher.send(text, context_id)
        finally:
            guard.after_send(text)

    # ---- 폴링 ---------------------------------------------------------------------

    async def poll_once(self) -> bool:
        """한 번 묻고, 새 장애 보고가 있으면 처리한다. 처리했으면 True."""
        for _ in range(8):
            decision = self.poll_guard.before_send("poll")
            if decision.action == Action.ALLOW:
                break
            if decision.action == Action.WAIT:
                await self.sleep(decision.wait_s)
                continue
            self.say(f"[Fixer] 폴링을 건너뜁니다: {decision.reason.value if decision.reason else decision.action.value}")
            if decision.reason and decision.reason.value in ("emergency_stop", "kill_switch"):
                raise SystemExit(f"비상 정지: {decision.reason.value}")
            return False
        else:
            return False

        reply = await self.watcher.send(protocol.encode("poll", seen=list(self.seen)), kind="poll")
        self.poll_guard.after_send("poll")
        if not reply.ok:
            self.say(f"[Fixer] 폴링 응답 이상: {reply.state} {clean_line(reply.text, 120)}")
            return False
        message, errors = schemas.check(reply.text, ("incident_report", "no_incident", "ack"))
        if errors:  # 형식이 맞지 않는 보고서는 분석하지 않고 저장소도 받지 않는다
            self._reject("장애 보고서 또는 응답", errors, reply.text)
            return False
        if message["type"] != "incident_report":
            return False

        key = message.get("incident_id", "?")
        self.say(f"\n[Fixer] 장애 보고를 받았습니다: {key}\n  요약: {message.get('summary', '')}")
        for symptom in message.get("symptoms", []):
            self.say(f"  - {symptom}")
        try:
            await self.handle_incident(message, reply)
        except ConversationStopped as stopped:
            self.say(f"[Fixer] 대화를 중단했습니다: {stopped}")
        finally:
            self.seen.append(key)
        return True

    # ---- 장애 하나를 처음부터 끝까지 --------------------------------------------------------

    async def handle_incident(self, report: dict, first_reply: Reply) -> None:
        context_id = first_reply.context_id
        key = report.get("incident_id", "incident")
        guard = ConversationGuard(self.s.guard_config, context_id, environ=self.environ, log=self.log.guard_logger())
        guard.on_receive(first_reply.text)  # 장애 보고가 첫 턴
        self._owner_gate(guard)

        feedback = None
        for attempt in range(1, self.s.max_attempts + 1):
            branch = f"fixer/{_slug(key)}-a{attempt}-{time.strftime('%H%M%S')}"
            workdir = Path(self.s.workdir) / branch.replace("/", "_")
            self.say(f"\n[Fixer] 시도 {attempt}: 저장소를 받아 분석합니다 ({workdir})")
            self.clone(self.s.repo_url, workdir, self.s.base_branch)
            git_ops.create_branch(workdir, branch)

            workspace = Workspace(workdir)
            fix = await run_fix(
                report, workspace, self.make_llm(guard), feedback,
                ask_watcher=self._asker(guard, context_id, key), max_questions=self.s.max_questions,
                max_diff_lines=self.s.max_diff_lines,
                run_tests=(lambda: workspace.run_tests(self.s.test_timeout_s)) if self.s.run_tests else None,
            )
            self.say(f"[Fixer] 분석 종료: 도구 호출 {fix.rounds}라운드, 토큰 {guard.tokens_used}/{self.s.guard_config.token_budget}")
            if not fix.usable:
                self.say(f"[Fixer] 쓸 수 있는 수정을 만들지 못했습니다 ({fix.stopped_reason}).")
                raise ConversationStopped(fix.stopped_reason or "no_fix")
            message = f"fix: {fix.change_summary.splitlines()[0][:70]}\n\n원인: {fix.root_cause[:500]}\n\nFixer Agent가 만들고 사람이 승인했습니다."
            self._gate_before_approval(workspace, fix, message)

            self._show_fix(fix)
            config_files = git_ops.config_file_changes(fix.files)
            if config_files and not self.approve(
                f"의존성 또는 배포 설정 파일({', '.join(config_files)}) 변경이 들어 있습니다. 앱 코드 변경과 별도로 승인해야 합니다. 이 변경을 승인할까요?"
            ):
                raise ConversationStopped("config_change_declined")
            if not self.approve(f"{branch} 브랜치로 push할까요? (main에는 push하지 않습니다)"):
                raise ConversationStopped("push_declined")
            git_ops.commit(workdir, message)
            git_ops.push(workdir, branch)
            self.say(f"[Fixer] push 완료. 아래 주소에서 PR을 만드세요 (merge는 직접 하세요):\n  {git_ops.compare_url(self.s.repo_url, self.s.base_branch, branch)}")

            ack = await self._send(guard, context_id, protocol.encode(
                "fix_proposal", incident_id=key, branch=branch, root_cause=fix.root_cause[:2000],
                change_summary=fix.change_summary[:2000], files=fix.files[:50]))
            self.say(f"[Fixer] Watcher 응답: {ack.text[:200]}")

            result = await self._verify_loop(guard, context_id, key, branch)
            if result and result.get("resolved"):
                await self._send_end(guard, context_id, "수정이 확인됐습니다. 감사합니다.")
                self.say("[Fixer] 해결됐습니다. 대화를 마칩니다.")
                return
            if attempt >= self.s.max_attempts or not self.approve("해결되지 않았습니다. 판정 결과를 보고 다시 시도할까요?"):
                await self._send_end(guard, context_id, "여기서 마칩니다.")
                raise ConversationStopped("not_resolved")
            feedback = {k: result.get(k) for k in ("verdict", "checks", "metrics", "notes")} if result else None

    def _gate_before_approval(self, workspace: Workspace, fix, commit_message: str) -> None:
        """사람에게 승인을 묻기 전의 마지막 검사. 하나라도 걸리면 승인을 묻지 않고 대화를 중단한다.

        run_fix 안에서도 같은 검사를 하지만, 여기서 독립적으로 한 번 더 한다. 이 검사들은 모델이 아니라
        우리 코드가 직접 하므로, 모델이 어떤 경로로 변경을 만들었든 push 전에 반드시 지나가야 한다.
        """
        files = git_ops.changed_files(workspace.root)
        diff = git_ops.diff(workspace.root)

        def stop(reason: str, detail: str) -> None:
            self.say(f"[Fixer] 승인을 묻지 않고 중단합니다 — {reason}: {detail}")
            self.log.write({"event": "gate_blocked", "reason": reason, "detail": clean_line(detail, 300)})
            raise ConversationStopped(reason)

        bad = git_ops.disallowed_changes(files)
        if bad:
            stop("forbidden_files", ", ".join(bad))
        if git_ops.diff_has_symlink(diff):
            stop("symlink_in_diff", "the change adds or modifies a symbolic link")
        lines = git_ops.changed_line_count(diff)
        if lines > self.s.max_diff_lines:
            stop("diff_too_large", f"{lines} changed lines (limit {self.s.max_diff_lines})")
        findings = (
            secret_scan.scan_diff(diff)
            + secret_scan.scan_text(fix.root_cause, "root_cause")
            + secret_scan.scan_text(fix.change_summary, "change_summary")
            + secret_scan.scan_text(commit_message, "commit_message")
        )
        if findings:
            stop("secret_in_diff", secret_scan.describe(findings))
        if self.s.run_tests:
            outcome = workspace.run_tests(self.s.test_timeout_s)
            if not outcome.passed:
                stop("tests_failed", clean_line(outcome.output.replace("\n", " | "), 300))
            # 시험을 돌리는 동안 허용되지 않은 파일(특히 tests/)이 바뀌지 않았는지 다시 본다.
            bad_after = git_ops.disallowed_changes(git_ops.changed_files(workspace.root))
            if bad_after:
                stop("forbidden_files", ", ".join(bad_after))

    def _asker(self, guard: ConversationGuard, context_id: str, key: str):
        """수정 루프에서 ask_watcher 도구가 부르는 함수. 질문과 답은 모두 guard와 A2A 로그를 거친다."""

        async def ask(question: str) -> str:
            self.say(f"[Fixer → Watcher] 질문: {question}")
            try:
                reply = await self._send(guard, context_id, protocol.encode("question", incident_id=key, question=question), expect=("answer",))
            except ConversationStopped as stopped:
                self.say(f"[Fixer] Watcher에게 더 물을 수 없습니다: {stopped}")
                return f"error: cannot ask the Watcher now ({stopped})"
            answer = reply.message
            if not answer or answer.get("type") != "answer":
                return f"error: unexpected reply from the Watcher: {reply.text[:200]}"
            self.say(f"[Watcher → Fixer] {answer.get('answer', '')[:300]} (근거 {len(answer.get('evidence') or [])}개)")
            return format_watcher_answer(answer)

        return ask

    async def _verify_loop(self, guard, context_id: str, key: str, branch: str) -> dict | None:
        previous = None
        while True:
            answer = self.ask("PR을 merge하고 배포(Actions)와 재시험(k6)을 마친 뒤 Enter를 누르세요 (중단하려면 q): ").strip().lower()
            if answer == "q":
                raise ConversationStopped("owner_quit_before_verify")
            fields = {"incident_id": key, "branch": branch}
            if previous:
                fields["previous_result"] = previous  # 같은 요청의 반복으로 오해되지 않게 이전 결과를 함께 보낸다
            reply = await self._send(guard, context_id, protocol.encode("verify_request", **fields), expect=("verify_result",))
            result = reply.message or {}
            self._show_verdict(result)
            if result.get("verdict") != "inconclusive":
                return result
            self.say("[Fixer] 판정을 내릴 수 없습니다. 재시험 부하가 충분했는지 확인하고 다시 시도하세요.")
            previous = {"verdict": result.get("verdict"), "metrics": result.get("metrics")}

    # ---- 화면 출력 ---------------------------------------------------------------------

    def _show_fix(self, fix) -> None:
        self.say(f"\n[Fixer] 원인: {fix.root_cause}\n[Fixer] 변경 요약: {fix.change_summary}\n[Fixer] 바뀐 파일: {', '.join(fix.files)}\n")
        lines = fix.diff.splitlines()
        self.say("\n".join(lines[:MAX_DIFF_LINES]))
        if len(lines) > MAX_DIFF_LINES:
            self.say(f"... ({len(lines) - MAX_DIFF_LINES}줄 생략)")

    def _show_verdict(self, result: dict) -> None:
        self.say(f"[Fixer] 재시험 판정: {result.get('verdict')}  ({result.get('notes', '')})")
        for check in result.get("checks", []):
            self.say(f"  {'✔' if check.get('ok') else '✘'} {check.get('name')}: 기대 {check.get('expected')}, 실제 {check.get('actual')}")

    # ---- 반복 실행 ----------------------------------------------------------------------

    async def run_forever(self, once: bool = False) -> None:
        self.say(f"[Fixer] Watcher {self.s.watcher_url} 를 {self.s.poll_s:g}초마다 확인합니다. 멈추려면 STOP 파일을 만들거나 Ctrl+C.")
        while True:
            try:
                handled = await self.poll_once()
            except SystemExit:
                raise
            except Exception as exc:
                self.say(f"[Fixer] 폴링 오류: {type(exc).__name__}: {exc}"[:300])
                handled = False
            if once:
                return
            await self.sleep(self.s.poll_s)


async def amain(once: bool) -> None:
    env = build_env()
    llm_cfg = llm_config(env, "fixer")
    settings = FixerSettings.from_env(env, llm_cfg)
    log = A2ALog(settings.log_path, "fixer", secrets=[settings.token, llm_cfg.api_key])
    watcher = WatcherClient(settings.watcher_url, settings.token, log)
    fixer = Fixer(settings, watcher, lambda guard: LLM(llm_cfg, guard, usage_log=log.write), log, environ=env)
    try:
        await fixer.run_forever(once=once)
    finally:
        await watcher.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--once", action="store_true", help="한 번만 묻고 끝낸다")
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        asyncio.run(amain(args.once))
    except KeyboardInterrupt:
        print("\n[Fixer] 중단했습니다.")


if __name__ == "__main__":
    main()
