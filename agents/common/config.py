"""설정 읽기. `.env.agents` 파일과 환경변수(우선)에서 읽는다.

LLM 설정은 공통 값이 기본이고, Agent 이름 접두어를 붙이면 그 Agent만 덮어쓴다.
  LLM_MODEL=...            모든 Agent의 기본값
  WATCHER_LLM_MODEL=...    Watcher만 이 값을 쓴다
  FIXER_LLM_MODEL=...      Fixer만 이 값을 쓴다
"""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

DEFAULT_BUDGETS = {"WATCHER": 300_000, "FIXER": 500_000}


def load_env_file(path: str | Path) -> dict[str, str]:
    """`KEY=value` 줄만 읽는다. 파일이 없으면 빈 딕셔너리."""
    path = Path(path)
    if not path.exists():
        return {}
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def build_env(path: str | Path = ".env.agents", environ: Mapping[str, str] | None = None) -> dict[str, str]:
    env = load_env_file(path)
    env.update(os.environ if environ is None else environ)
    return env


def setting(env: Mapping[str, str], agent: str, name: str, default: str | None = None) -> str | None:
    """`AGENT_NAME`을 먼저 보고, 없으면 `NAME`, 그래도 없으면 기본값."""
    for key in (f"{agent.upper()}_{name}", name):
        value = env.get(key)
        if value not in (None, ""):
            return value
    return default


@dataclass(frozen=True)
class LLMConfig:
    base_url: str
    model: str
    api_key: str
    token_budget: int

    def __repr__(self) -> str:  # 키가 로그에 찍히지 않게 한다.
        return f"LLMConfig(base_url={self.base_url!r}, model={self.model!r}, api_key=***, token_budget={self.token_budget})"


def llm_config(env: Mapping[str, str], agent: str) -> LLMConfig:
    missing = [
        name
        for name in ("LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY")
        if not setting(env, agent, name)
    ]
    if missing:
        raise ValueError(f"{agent}: missing settings: {', '.join(missing)} (or {agent.upper()}_ prefixed)")
    budget = setting(env, agent, "TOKEN_BUDGET", str(DEFAULT_BUDGETS.get(agent.upper(), 300_000)))
    return LLMConfig(
        base_url=setting(env, agent, "LLM_BASE_URL"),
        model=setting(env, agent, "LLM_MODEL"),
        api_key=setting(env, agent, "LLM_API_KEY"),
        token_budget=int(budget),
    )
