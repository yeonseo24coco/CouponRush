"""Watcher에게 말을 거는 A2A 클라이언트. 보내고 받은 모든 메시지를 로그에 남긴다."""

from dataclasses import dataclass

import httpx
from a2a.client import ClientConfig, create_client
from a2a.helpers import get_artifact_text, new_text_message
from a2a.types import Role, SendMessageRequest, TaskState

from agents.common import protocol
from agents.common.a2a_log import A2ALog


@dataclass
class Reply:
    state: str
    text: str
    task_id: str
    context_id: str

    @property
    def message(self) -> dict | None:
        return protocol.decode(self.text)

    @property
    def ok(self) -> bool:
        return self.state == "TASK_STATE_COMPLETED"


class WatcherClient:
    def __init__(self, base_url: str, token: str, log: A2ALog, http: httpx.AsyncClient | None = None, timeout: float = 240.0):
        self.base_url = base_url.rstrip("/")
        self.log = log
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._http = http or httpx.AsyncClient(headers=headers, timeout=timeout)
        self._client = None

    async def connect(self, agent=None) -> None:
        """Agent Card(공개)를 읽어 클라이언트를 만든다. agent로 카드를 직접 줄 수도 있다."""
        self._client = await create_client(
            agent=agent or self.base_url, client_config=ClientConfig(streaming=False, httpx_client=self._http)
        )

    async def close(self) -> None:
        if self._client:
            await self._client.close()
        await self._http.aclose()

    async def send(self, text: str, context_id: str | None = None, kind: str = "message") -> Reply:
        if self._client is None:
            await self.connect()
        message = new_text_message(text, role=Role.ROLE_USER, context_id=context_id)
        self.log.record("out", text, context_id=context_id, message_id=message.message_id, peer="watcher", kind=kind)

        async for chunk in self._client.send_message(SendMessageRequest(message=message)):
            if not chunk.HasField("task"):
                continue
            task = chunk.task
            reply_text = "".join(get_artifact_text(a) for a in task.artifacts)
            if not reply_text and task.status.HasField("message"):
                from a2a.helpers import get_message_text

                reply_text = get_message_text(task.status.message)
            state = TaskState.Name(task.status.state)
            decoded = protocol.decode(reply_text)
            reply_kind = "poll_reply" if kind == "poll" and (decoded or {}).get("type") == "no_incident" else "message"
            self.log.record(
                "in", reply_text, context_id=task.context_id, task_id=task.id, message_id=f"{task.id}:reply",
                peer="watcher", kind=reply_kind, state=state,
            )
            return Reply(state, reply_text, task.id, task.context_id)
        raise RuntimeError("the Watcher returned no task")
