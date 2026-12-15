"""MCP 서버의 도구 목록과 4개 도구 결과를 출력한다. mcp-zabbix 컨테이너 안에서 실행한다.

docker compose ... exec -T mcp-zabbix python - < scripts/mcp_check.py
"""

import asyncio
import json

from mcp import Client

CALLS = [
    ("get_active_problems", {}),
    ("get_coupon_stats", {}),
    ("get_host_summary", {}),
    ("get_item_history", {"item_key": "coupon.issued_count", "minutes": 10}),
]


async def main() -> None:
    async with Client("http://localhost:8000/mcp") as client:
        tools = await client.list_tools()
        print("tools:", [tool.name for tool in tools.tools])
        for name, args in CALLS:
            result = await client.call_tool(name, args)
            text = "".join(getattr(block, "text", "") for block in result.content)
            try:
                text = json.dumps(json.loads(text), ensure_ascii=False)
            except ValueError:
                pass
            print(f"\n== {name} {'ERROR' if result.is_error else 'ok'} ({len(text)} chars)")
            print(text[:900])


asyncio.run(main())
