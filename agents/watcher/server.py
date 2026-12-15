"""Watcher 서버: A2A 서버(Agent Card 공개)와 Zabbix 감시 루프를 함께 띄운다.

  python -m agents.watcher.server
"""

import asyncio
import contextlib
import hmac
import os
import sys
from dataclasses import dataclass
from pathlib import Path

import uvicorn
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from agents.common.a2a_log import A2ALog
from agents.common.config import build_env, llm_config, setting
from agents.common.guard import ConversationGuard, GuardConfig
from agents.common.llm import LLM
from agents.watcher import reporter
from agents.watcher.executor import WatcherDeps, WatcherExecutor
from agents.watcher.incidents import IncidentTracker
from agents.watcher.zabbix_mcp import LOG_TOOL_NAMES, ZabbixMCP

RPC_PATH = "/a2a/"


@dataclass(frozen=True)
class Settings:
    mcp_url: str
    logs_mcp_url: str
    token: str
    public_url: str
    port: int
    poll_s: float
    settle_s: float
    expected_total: int
    owner_wait_s: float
    approve_file: str
    log_path: str

    @classmethod
    def from_env(cls, env) -> "Settings":
        token = setting(env, "WATCHER", "TOKEN", "")
        if not token and env.get("WATCHER_ALLOW_NO_TOKEN") != "1":
            raise SystemExit("WATCHER_TOKEN is required (set WATCHER_ALLOW_NO_TOKEN=1 only for local tests)")
        return cls(
            mcp_url=setting(env, "WATCHER", "MCP_URL", "http://mcp-zabbix:8000/mcp"),
            logs_mcp_url=setting(env, "WATCHER", "LOGS_MCP_URL", "http://mcp-logs:8000/mcp"),
            token=token,
            public_url=setting(env, "WATCHER", "PUBLIC_URL", f"http://localhost:9100{RPC_PATH}"),
            port=int(setting(env, "WATCHER", "PORT", "9100")),
            poll_s=float(setting(env, "WATCHER", "POLL_S", "30")),
            settle_s=float(setting(env, "WATCHER", "SETTLE_S", "45")),
            expected_total=int(setting(env, "WATCHER", "EXPECTED_TOTAL", "100")),
            owner_wait_s=float(env.get("GUARD_OWNER_WAIT_S") or 120),
            approve_file=env.get("GUARD_APPROVE_FILE") or "APPROVE",
            log_path=setting(env, "WATCHER", "LOG_PATH", "logs/a2a.jsonl"),
        )


def agent_card(settings: Settings) -> AgentCard:
    return AgentCard(
        name="Zabbix Watcher",
        description=(
            "쿠폰 서비스를 감시한다. Zabbix(읽기 전용 MCP)로 장애를 감지해 증상과 수치를 보고하고, "
            "수정 후 재시험 결과를 판정한다. 원인 분석과 수정은 하지 않는다. 호출하려면 Bearer 토큰이 필요하다."
        ),
        version="1.0.0",
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        capabilities=AgentCapabilities(streaming=False),
        supported_interfaces=[AgentInterface(protocol_binding="JSONRPC", url=settings.public_url, protocol_version="1.0")],
        skills=[
            AgentSkill(
                id="report_incident",
                name="장애 보고",
                description='{"type": "poll", "seen": [...]} 를 보내면 새 장애 보고(incident_report) 또는 no_incident 를 돌려준다.',
                tags=["monitoring", "zabbix"],
                examples=['{"type": "poll", "seen": []}'],
            ),
            AgentSkill(
                id="verify_fix",
                name="재시험 판정",
                description='{"type": "verify_request", "incident_id": "..."} 를 보내면 최신 지표로 해결 여부를 판정(verify_result)한다.',
                tags=["monitoring", "verification"],
                examples=['{"type": "verify_request", "incident_id": "inc-...#1"}'],
            ),
        ],
    )


class BearerAuth:
    """A2A 호출 경로에만 Bearer 토큰을 요구한다. Agent Card는 공개."""

    def __init__(self, app, token: str):
        self.app, self.token = app, token

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"].startswith(RPC_PATH) and self.token:
            header = dict(scope["headers"]).get(b"authorization", b"").decode()
            supplied = header[7:] if header.lower().startswith("bearer ") else ""
            if not hmac.compare_digest(supplied.encode(), self.token.encode()):
                await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
                return
        await self.app(scope, receive, send)


async def monitor_loop(deps: WatcherDeps, settings: Settings, model_name: str) -> None:
    """Problem 목록을 주기적으로 보고(LLM 없음), 안정된 새 장애에만 보고서를 쓴다(LLM 사용)."""
    tracker, mcp, log = deps.tracker, deps.mcp, deps.log
    while True:
        try:
            problems = (await mcp.call("get_active_problems")).get("problems", [])
            event = tracker.update(problems)
            if event and tracker.current:
                log.write({"event": "incident", "action": event, "incident": tracker.current.key,
                           "problems": [p.get("name") for p in problems]})
            elif event == "resolved":
                log.write({"event": "incident", "action": "resolved"})

            incident = tracker.needs_report()
            if incident is not None:
                key = incident.key
                guard = ConversationGuard(
                    GuardConfig(max_turns=None, max_per_minute=None, min_interval_s=0, similarity_threshold=None,
                                owner_check_every=None, token_budget=deps.report_token_budget,
                                task_timeout_s=180, stop_file=deps.guard_config.stop_file, latching=False),
                    f"report-{key}", environ=deps.environ or os.environ, log=log.guard_logger(),
                )
                try:
                    report = await reporter.build_report(incident, mcp, deps.make_llm(guard), model_name, logs=deps.logs_mcp)
                except Exception as exc:
                    incident.report_failed_at = tracker.clock()
                    log.write({"event": "report_failed", "incident": key, "detail": f"{type(exc).__name__}: {exc}"[:300]})
                else:
                    if tracker.current is incident and incident.key == key:
                        incident.report = report
                        log.write({"event": "report_ready", "incident": key, "tokens": guard.tokens_used})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.write({"event": "monitor_error", "detail": f"{type(exc).__name__}: {exc}"[:300]})
        await asyncio.sleep(settings.poll_s)


def create_app(settings: Settings, deps: WatcherDeps, model_name: str = "", run_monitor: bool = True) -> Starlette:
    card = agent_card(settings)
    handler = DefaultRequestHandler(agent_executor=WatcherExecutor(deps), task_store=InMemoryTaskStore(), agent_card=card)
    routes = [*create_agent_card_routes(card), *create_jsonrpc_routes(handler, rpc_url=RPC_PATH)]

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        task = asyncio.create_task(monitor_loop(deps, settings, model_name)) if run_monitor else None
        try:
            yield
        finally:
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    return Starlette(routes=routes, lifespan=lifespan, middleware=[Middleware(BearerAuth, token=settings.token)])


def build(env=None) -> tuple[Starlette, Settings]:
    env = build_env() if env is None else env
    settings = Settings.from_env(env)
    llm_cfg = llm_config(env, "watcher")
    log = A2ALog(settings.log_path, "watcher", secrets=[settings.token, llm_cfg.api_key])
    guard_config = GuardConfig.from_env(env, token_budget=llm_cfg.token_budget)

    def make_llm(guard):
        return LLM(llm_cfg, guard, usage_log=log.write)

    deps = WatcherDeps(
        mcp=ZabbixMCP(settings.mcp_url),
        tracker=IncidentTracker(settle_s=settings.settle_s),
        log=log,
        guard_config=guard_config,
        make_llm=make_llm,
        expected_total=settings.expected_total,
        approve_file=settings.approve_file,
        owner_wait_s=settings.owner_wait_s,
        environ=dict(env),
        report_token_budget=llm_cfg.token_budget,
        logs_mcp=ZabbixMCP(settings.logs_mcp_url, allowed=LOG_TOOL_NAMES) if settings.logs_mcp_url else None,
    )
    return create_app(settings, deps, model_name=llm_cfg.model), settings


def main() -> None:
    app, settings = build()
    print(f"watcher listening on 0.0.0.0:{settings.port} (public url {settings.public_url})", file=sys.stderr)
    uvicorn.run(app, host="0.0.0.0", port=settings.port, log_level="warning")


if __name__ == "__main__":
    main()
