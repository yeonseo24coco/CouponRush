"""Watcher의 A2A 실행기: Fixer가 보낸 메시지를 종류별로 처리한다."""

import asyncio
import os
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from a2a.helpers import get_message_text, new_task_from_user_message, new_text_message, new_text_part
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.tasks import TaskUpdater
from a2a.types import TaskState

from agents.common import protocol, schemas
from agents.common.a2a_log import A2ALog
from agents.common.guard import Action, ConversationGuard, GuardConfig, poll_config
from agents.common.llm import LLM, LLMStopped
from agents.watcher import reporter
from agents.watcher.incidents import IncidentTracker
from agents.watcher.zabbix_mcp import ZabbixMCP

MAX_CONVERSATIONS = 50
INBOUND_TYPES = frozenset({"poll", "fix_proposal", "verify_request", "question"})  # Fixer가 Watcher에게 보내는 메시지


@dataclass
class WatcherDeps:
    mcp: ZabbixMCP
    tracker: IncidentTracker
    log: A2ALog
    guard_config: GuardConfig
    make_llm: Callable[[ConversationGuard], LLM]
    expected_total: int = 100
    approve_file: str = "APPROVE"
    owner_wait_s: float = 120.0
    environ: dict | None = None
    sleep: Callable = asyncio.sleep
    verify_wait_s: float = 25.0
    report_token_budget: int = 300_000
    validate_outgoing: bool = True  # 내가 보낼 답도 스키마에 맞는지 확인한다 (시험에서만 끈다)
    logs_mcp: ZabbixMCP | None = None  # 로그 조회 MCP (없으면 로그 근거 없이 동작)


class WatcherExecutor(AgentExecutor):
    def __init__(self, deps: WatcherDeps):
        self.deps = deps
        self.poll_guard = ConversationGuard(
            poll_config(deps.guard_config), "poll", environ=deps.environ or os.environ,
            log=deps.log.guard_logger(),
        )
        self.conversations: OrderedDict[str, ConversationGuard] = OrderedDict()

    # ---- 대화별 guard ------------------------------------------------------------

    def guard_for(self, context_id: str) -> ConversationGuard:
        guard = self.conversations.get(context_id)
        if guard is None:
            guard = ConversationGuard(
                self.deps.guard_config,
                context_id,
                environ=self.deps.environ or os.environ,
                log=self.deps.log.guard_logger(),
            )
            self.conversations[context_id] = guard
            while len(self.conversations) > MAX_CONVERSATIONS:
                self.conversations.popitem(last=False)
        return guard

    async def _wait_for_owner(self, guard: ConversationGuard) -> bool:
        """서버에 APPROVE 파일이 생기면 승인으로 보고 파일을 지운다. 시간이 지나면 거절로 본다."""
        path = Path(self.deps.approve_file)
        deadline = time.monotonic() + self.deps.owner_wait_s
        self.deps.log.write({"event": "owner_check_waiting", "context_id": guard.conversation_id,
                             "detail": f"create {path} to approve, within {self.deps.owner_wait_s:g}s"})
        while time.monotonic() < deadline:
            if path.exists():
                try:
                    path.unlink()
                except OSError:
                    pass
                return True
            await self.deps.sleep(2)
        return False

    # ---- 보내기 --------------------------------------------------------------------

    async def _guarded_reply(self, guard: ConversationGuard, text: str) -> tuple[str, int]:
        for _ in range(5):
            decision = guard.before_send(text)
            if decision.action == Action.ALLOW:
                guard.after_send(text)
                return text, TaskState.TASK_STATE_COMPLETED
            if decision.action == Action.WAIT:
                await self.deps.sleep(decision.wait_s)
                continue
            if decision.action == Action.OWNER_CHECK:
                approved = await self._wait_for_owner(guard)
                guard.owner_decision(approved)
                if not approved:
                    break
                continue
            break
        reason = guard.last_stop_reason or "blocked"
        return protocol.encode("ack", stopped=reason), TaskState.TASK_STATE_FAILED

    # ---- A2A 진입점 ----------------------------------------------------------------

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task = context.current_task or new_task_from_user_message(context.message)
        if not context.current_task:
            await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        text = get_message_text(context.message)
        message = protocol.decode(text)
        is_poll = bool(message and message["type"] == "poll")

        self.deps.log.record(
            "in", text, context_id=task.context_id, task_id=task.id, message_id=context.message.message_id,
            peer="fixer", kind="poll" if is_poll else "message",
        )

        rejection = self._reject_invalid(message, task.context_id)
        try:
            if rejection is not None:
                reply, state, kind = rejection, TaskState.TASK_STATE_FAILED, "message"
            elif is_poll:
                reply, state, kind = self._handle_poll(message, task.context_id)
            else:
                reply, state, kind = await self._handle_conversation(message, text, task.context_id)
        except LLMStopped as stopped:
            reply, state, kind = protocol.encode("ack", stopped=str(stopped)), TaskState.TASK_STATE_FAILED, "message"
        except Exception as exc:  # 어떤 오류도 Task 실패로 알린다
            reply = protocol.encode("ack", error=f"{type(exc).__name__}: {exc}"[:300])
            state, kind = TaskState.TASK_STATE_FAILED, "message"

        if self.deps.validate_outgoing:
            _, errors = schemas.check(reply)
            if errors:  # 내 버그로 잘못된 답이 나가는 것을 막는다. 받는 쪽도 어차피 거부한다.
                self.deps.log.write({"event": "schema_rejected", "side": "out", "context_id": task.context_id, "errors": errors})
                reply = protocol.encode("ack", error="internal error: the reply did not match the message schema")
                state, kind = TaskState.TASK_STATE_FAILED, "message"

        self.deps.log.record(
            "out", reply, context_id=task.context_id, task_id=task.id, message_id=f"{task.id}:reply",
            peer="fixer", kind=kind, state=TaskState.Name(state),
        )
        await updater.add_artifact(parts=[new_text_part(reply, media_type="text/plain")], name="reply", artifact_id=f"{task.id}:reply")
        await updater.update_status(state, new_text_message(reply if state != TaskState.TASK_STATE_COMPLETED else "done"))

    def _reject_invalid(self, message: dict | None, context_id: str) -> str | None:
        """Fixer가 보낸 메시지가 스키마에 맞지 않으면 거부하는 답(ack)을 돌려준다. 맞으면 None."""
        if message is None or message["type"] not in INBOUND_TYPES:
            return None
        errors = schemas.validate(message)
        if not errors:
            return None
        self.deps.log.write({"event": "schema_rejected", "side": "in", "context_id": context_id, "errors": errors})
        return protocol.encode("ack", error=f"invalid {message['type']} message: {errors[0]}"[:300])

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        raise NotImplementedError("cancel is not supported")

    # ---- 폴링 ---------------------------------------------------------------------

    def _handle_poll(self, message: dict, context_id: str) -> tuple[str, int, str]:
        decision = self.poll_guard.before_send("poll")
        if decision.action != Action.ALLOW:
            return protocol.encode("ack", stopped=decision.reason.value if decision.reason else "blocked"), \
                TaskState.TASK_STATE_REJECTED, "poll_reply"
        self.poll_guard.after_send("poll")

        seen = message.get("seen") if isinstance(message.get("seen"), list) else []
        incident = self.deps.tracker.undelivered([str(s) for s in seen])
        if incident is None:
            current = self.deps.tracker.current
            return protocol.encode("no_incident", open=1 if current else 0,
                                   waiting_for_report=bool(current and current.report is None)), \
                TaskState.TASK_STATE_COMPLETED, "poll_reply"

        text = protocol.encode("incident_report", **incident.report)
        guard = self.guard_for(context_id)
        guard.after_send(text)  # 장애 보고가 이 대화의 첫 턴
        return text, TaskState.TASK_STATE_COMPLETED, "message"

    # ---- 장애 대화 ------------------------------------------------------------------

    async def _handle_conversation(self, message: dict | None, text: str, context_id: str) -> tuple[str, int, str]:
        guard = self.guard_for(context_id)

        decision = None
        for _ in range(3):
            decision = guard.on_receive(text)
            if decision.action != Action.OWNER_CHECK:
                break
            approved = await self._wait_for_owner(guard)
            guard.owner_decision(approved)
            if not approved:
                return protocol.encode("ack", stopped="owner_declined"), TaskState.TASK_STATE_FAILED, "message"
        if decision.action == Action.IGNORE:
            return protocol.encode("ack", ignored=decision.reason.value), TaskState.TASK_STATE_COMPLETED, "message"
        if decision.action == Action.STOP:
            closed = decision.reason and decision.reason.value == "end_signal"
            return (
                protocol.encode("ack", closed=True) if closed else protocol.encode("ack", stopped=decision.reason.value),
                TaskState.TASK_STATE_COMPLETED if closed else TaskState.TASK_STATE_FAILED,
                "message",
            )
        if message is None:
            return protocol.encode("ack", error="unrecognized message; expected a JSON message with a known type"), \
                TaskState.TASK_STATE_FAILED, "message"

        kind = message["type"]
        if kind == "fix_proposal":
            body = protocol.encode(
                "ack", note="fix_proposal received. Ask for verification with verify_request after the change is deployed and re-tested.",
                branch=message.get("branch"),
            )
        elif kind == "verify_request":
            body = await self._verify(guard, message)
        elif kind == "question":
            body = await self._answer(guard, message)
        else:
            body = protocol.encode("ack", error=f"unsupported message type for Watcher: {kind}")

        reply, state = await self._guarded_reply(guard, body)
        return reply, state, "message"

    async def _answer(self, guard: ConversationGuard, message: dict) -> str:
        """Fixer의 질문에 사실과 근거(로그 원문)만으로 답한다."""
        question = str(message.get("question") or "").strip()
        if not question:
            return protocol.encode("ack", error="question text is required")
        result = await reporter.answer_question(
            question, self.deps.tracker.current, self.deps.mcp, self.deps.logs_mcp, self.deps.make_llm(guard)
        )
        return protocol.encode("answer", incident_id=message.get("incident_id"), **result)

    async def _verify(self, guard: ConversationGuard, message: dict) -> str:
        requested_at = time.time()
        result = await reporter.verify(
            self.deps.mcp, self.deps.expected_total, requested_at, wait_s=self.deps.verify_wait_s, sleep=self.deps.sleep
        )
        notes = await reporter.narrate(self.deps.make_llm(guard), result)
        return protocol.encode(
            "verify_result",
            incident_id=message.get("incident_id"),
            verdict=result["verdict"],
            resolved=result["resolved"],
            checks=result["checks"],
            metrics=result["metrics"],
            fresh_sample=result["fresh_sample"],
            notes=notes,
        )
