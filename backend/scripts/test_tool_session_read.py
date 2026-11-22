"""Offline checks for the session_get and session_last_messages tools.

Runs the tools against a stub gateway (httpx.MockTransport), so no backend,
model or network is needed. Covers: session_get fields + status hint, 404;
session_last_messages default n=1, n>1, n beyond length, empty transcript,
long-content truncation, 404; and the work-assistant seed row.

Run from backend/:  python scripts/test_tool_session_read.py
"""
import asyncio
import json
import sys

import httpx

import _common  # noqa: F401 — sets sys.path so `app.*` imports resolve
from _common import ok, fail, section

import app.adapters.tools.session_get as session_get_module
from app.adapters.tools.session_get import SessionGetTool
from app.adapters.tools.session_last_messages import SessionLastMessagesTool

FAILURES: list[str] = []


def check(condition: bool, label: str) -> None:
    if condition:
        ok(label)
    else:
        fail(label)
        FAILURES.append(label)


async def run_with(tool, routes: dict, **kwargs) -> tuple[str, list]:
    """Run `tool` once against a gateway answering path -> (status, body)."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        status, body = routes.get(request.url.path, (404, {"detail": "not found"}))
        return httpx.Response(status, json=body)

    real_client = httpx.AsyncClient

    def stub_client(**kw):
        return real_client(transport=httpx.MockTransport(handler), **kw)

    session_get_module.httpx.AsyncClient = stub_client
    try:
        result = await tool.execute(**kwargs)
    finally:
        session_get_module.httpx.AsyncClient = real_client
    return result, seen


def msgs(count: int) -> list[dict]:
    return [
        {"id": f"m{i}", "role": "agent" if i % 2 else "user", "content": f"msg {i}",
         "created_at": f"2026-11-22T00:00:{i:02d}Z", "from_session_id": "s-x" if i == 2 else None}
        for i in range(1, count + 1)
    ]


async def main() -> int:
    section("session_get")
    path = "/api/v1/sessions/s1"
    result, seen = await run_with(SessionGetTool(), {path: (200, {
        "id": "s1", "title": "T", "agent_id": "main-agent", "status": "WAITING_USER",
        "system_prompt_snapshot": "long prompt", "last_message_at": "2026-11-22T00:00:00Z",
    })}, session_id="s1")
    data = json.loads(result)
    check(seen[0].method == "GET" and seen[0].url.path == path, f"GETs {path}")
    check(data["status"] == "WAITING_USER" and "status_meaning" in data,
          f"returns status with hint: {data.get('status_meaning')!r}")
    check("system_prompt_snapshot" not in data, "drops prompt snapshot noise")
    result, _ = await run_with(SessionGetTool(), {}, session_id="nope")
    check(result == "Error: Session nope not found.", f"404: {result!r}")

    section("session_last_messages")
    mpath = "/api/v1/sessions/s1/messages"
    result, seen = await run_with(SessionLastMessagesTool(), {mpath: (200, msgs(5))}, session_id="s1")
    check(seen[0].url.path == mpath, f"GETs {mpath}")
    check("msg 5" in result and "msg 4" not in result and "Last 1 of 5" in result,
          "default n=1 returns only the latest")
    result, _ = await run_with(SessionLastMessagesTool(), {mpath: (200, msgs(5))}, session_id="s1", n=4)
    check("msg 2" in result and "msg 1" not in result and "from=s-x" in result
          and result.index("msg 2") < result.index("msg 5"),
          "n=4 returns last four oldest first, with sender")
    result, _ = await run_with(SessionLastMessagesTool(), {mpath: (200, msgs(2))}, session_id="s1", n=10)
    check("Last 2 of 2" in result, "n beyond length returns all")
    result, _ = await run_with(SessionLastMessagesTool(), {mpath: (200, [])}, session_id="s1")
    check("no messages" in result, f"empty transcript: {result!r}")
    big = [{"role": "tool", "content": "x" * 20000, "created_at": "t"}]
    result, _ = await run_with(SessionLastMessagesTool(), {mpath: (200, big)}, session_id="s1")
    check("truncated" in result and len(result) < 9000, "long content is truncated")
    result, _ = await run_with(SessionLastMessagesTool(), {}, session_id="nope")
    check(result == "Error: Session nope not found.", f"404: {result!r}")

    section("seed + registry")
    from app.adapters.tools import registry
    import app.adapters.tools  # noqa: F401 — registers built-ins
    from app.db.seed_agents import seed_agent_templates
    seeds = {t.id: t for t in seed_agent_templates()}
    wa = seeds.get("work-assistant")
    check(wa is not None and wa.openai_model == "deepseek-flash", "work-assistant seeded on deepseek-flash")
    unknown = [n for n in (wa.tool_names if wa else []) if n not in registry._REGISTRY]
    check(not unknown, f"all its tools are registered (unknown: {unknown})")
    check(not registry._REGISTRY["session_get"].requires_approval
          and not registry._REGISTRY["session_last_messages"].requires_approval,
          "both read tools need no approval")

    if FAILURES:
        print(f"\n{len(FAILURES)} failure(s)")
        return 1
    print("\nall checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
