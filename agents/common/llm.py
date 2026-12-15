"""OpenAI 호환 Chat Completions 클라이언트. base_url, 모델, 키는 설정에서 온다."""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from agents.common.config import LLMConfig
from agents.common.guard import Action, ConversationGuard


class LLMStopped(RuntimeError):
    """guard가 LLM 호출을 막았다 (예산 초과, 비상 정지 등)."""

    def __init__(self, decision):
        super().__init__(f"{decision.reason.value if decision.reason else decision.action.value}: {decision.detail}")
        self.decision = decision


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]
    parse_error: str | None = None


@dataclass
class LLMReply:
    content: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    message: dict[str, Any] = field(default_factory=dict)  # 대화 기록에 그대로 덧붙이는 assistant 메시지
    prompt_tokens: int = 0
    completion_tokens: int = 0
    finish_reason: str | None = None


class LLM:
    def __init__(
        self,
        config: LLMConfig,
        guard: ConversationGuard | None = None,
        client: Any = None,
        usage_log: Callable[[dict], None] | None = None,
    ):
        self.config = config
        self.guard = guard
        self.usage_log = usage_log
        if client is None:
            from openai import AsyncOpenAI

            client = AsyncOpenAI(base_url=config.base_url, api_key=config.api_key, timeout=120.0, max_retries=2)
        self._client = client

    async def chat(self, messages: list[dict], tools: list[dict] | None = None) -> LLMReply:
        if self.guard:
            decision = self.guard.before_llm_call()
            if decision.action != Action.ALLOW:
                raise LLMStopped(decision)

        # temperature 등 선택 인자는 보내지 않는다 (제공사마다 허용 범위가 다르다).
        kwargs: dict[str, Any] = {"model": self.config.model, "messages": messages}
        if tools:
            kwargs["tools"] = tools
        response = await self._client.chat.completions.create(**kwargs)

        choice = response.choices[0]
        message = choice.message
        usage = getattr(response, "usage", None)
        prompt_tokens = getattr(usage, "prompt_tokens", 0) or 0
        completion_tokens = getattr(usage, "completion_tokens", 0) or 0
        if self.guard:
            self.guard.add_tokens(prompt_tokens + completion_tokens)
        if self.usage_log:
            self.usage_log({
                "event": "llm_usage",
                "context_id": self.guard.conversation_id if self.guard else None,
                "model": self.config.model,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
            })

        calls = []
        for call in message.tool_calls or []:
            raw = call.function.arguments or "{}"
            try:
                arguments, error = json.loads(raw), None
                if not isinstance(arguments, dict):
                    arguments, error = {}, "tool arguments must be a JSON object"
            except json.JSONDecodeError as exc:
                arguments, error = {}, f"invalid JSON arguments: {exc}"
            calls.append(ToolCall(call.id, call.function.name, arguments, error))

        assistant: dict[str, Any] = {"role": "assistant", "content": message.content or ""}
        if message.tool_calls:
            assistant["tool_calls"] = [
                {"id": c.id, "type": "function", "function": {"name": c.function.name, "arguments": c.function.arguments or "{}"}}
                for c in message.tool_calls
            ]
        return LLMReply(
            content=message.content or "",
            tool_calls=calls,
            message=assistant,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            finish_reason=choice.finish_reason,
        )
