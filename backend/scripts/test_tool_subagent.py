"""Hermetic check for the `subagent` tool — spawn + working_dir.

No network, no server, no git. Exercises:
  - SubagentTool.execute end-to-end, with httpx.AsyncClient redirected to the
    in-process FastAPI app (ASGITransport) so the tool drives the real sessions
    router + mock DB. Asserts the child records its parent and inherits the
    caller's directory.
  - working_dir: explicit, relative (resolved against the caller's), missing
    (refused before any session is created), omitted (inherits).
  - The schema has no `isolation` (worktree isolation was removed) and the
    description neither promises automatic result reporting nor tells the
    caller to poll.
"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path

import _common  # noqa: F401 — sys.path + .env
from _common import ok, fail, info, section

_common.use_isolated_state("augentia-subagent-")

import httpx
from app.main import app
from app.adapters.tools.subagent import SubagentTool


async def _ensure_agent(client: httpx.AsyncClient) -> str:
    """Create a minimal tool-use agent template; return its id."""
    r = await client.post("/api/v1/agents", json={
        "name": "subagent-e2e",
        "description": "tool-use agent for the subagent e2e check",
        "agent_type": "tool_use",
        "system_prompt": "You are a test agent.",
        "tool_names": ["read"],
    })
    assert r.status_code == 201, (r.status_code, r.text)
    return r.json()["id"]


def _child_id(result: str) -> str | None:
    for line in result.splitlines():
        if "session_id:" in line:
            return line.split("session_id:")[1].strip()
    return None


async def main() -> int:
    section("subagent tool: spawn + working_dir (hermetic)")
    tool = SubagentTool()
    failures = 0

    # ---- schema ----
    section("schema")
    props = tool.parameters_schema()["properties"]
    if "working_dir" in props:
        ok("schema exposes working_dir")
    else:
        fail(f"working_dir missing from schema: {sorted(props)}"); failures += 1
    if "isolation" not in props:
        ok("schema has no isolation (worktree isolation removed)")
    else:
        fail(f"isolation still in schema: {sorted(props)}"); failures += 1
    if "reported back" not in tool.description and "POST its results" not in tool.description:
        ok("description does not promise automatic result reporting")
    else:
        fail("description still claims results are POSTed back automatically"); failures += 1
    # The description must not send the caller into a polling loop either: the
    # orchestrator used to sleep-and-poll after every launch because the tool
    # text said "poll it".
    if "poll" not in tool.description.lower():
        ok("description does not tell the caller to poll")
    else:
        fail("description still tells the caller to poll"); failures += 1

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        td = Path(td)
        failures += await _execute_e2e(tool, td)
        failures += await _working_dir_e2e(tool, td)

    if failures:
        print(f"\n{failures} CHECK(S) FAILED")
        return 1
    print("\nALL SUBAGENT CHECKS PASSED")
    return 0


def _asgi_patch():
    """Point every httpx.AsyncClient the tool creates at the in-process app."""
    transport = httpx.ASGITransport(app=app)
    real_client = httpx.AsyncClient

    def patched(*args, **kwargs):
        kwargs.pop("timeout", None)
        return real_client(transport=transport, base_url="http://test", **kwargs)

    return transport, real_client, patched


async def _execute_e2e(tool: SubagentTool, td: Path) -> int:
    section("execute end-to-end (spawn through the router)")
    transport, real_client, patched = _asgi_patch()
    parent_dir = td / "e2e_parent"
    parent_dir.mkdir()

    import app.adapters.tools.subagent as sa
    failures = 0
    try:
        sa.httpx.AsyncClient = patched  # type: ignore[assignment]
        async with real_client(transport=transport, base_url="http://test") as c:
            agent_id = await _ensure_agent(c)
            r = await c.post("/api/v1/sessions", json={
                "agent_id": agent_id, "source_dir": str(parent_dir),
            })
            assert r.status_code == 201, (r.status_code, r.text)
            parent_id = r.json()["id"]
            info(f"parent session: {parent_id}")

            # A parent .env with real config: the child must NOT get a copy of it.
            (parent_dir / ".env").write_text(
                "OPENAI_API_KEY=sk-e2e\nOPENAI_MODEL=gpt-4o\n", encoding="utf-8"
            )

            tool.session_id = parent_id
            tool.working_dir = str(parent_dir)
            result = await tool.execute(agent_id=agent_id, task="say hi")
            info(result.splitlines()[0])

            child_id = _child_id(result)
            if not child_id:
                fail(f"could not parse child session id from result:\n{result}")
                return failures + 1
            child = (await c.get(f"/api/v1/sessions/{child_id}")).json()
            child_wd = child["working_dir"]
            info(f"child working_dir: {child_wd}")

            if child["parent_session_id"] == parent_id:
                ok("child records parent_session_id")
            else:
                fail(f"child parent_session_id={child['parent_session_id']!r}"); failures += 1
            if Path(child_wd) == parent_dir.resolve():
                ok("child inherits the caller's working dir")
            else:
                fail(f"child working_dir={child_wd!r}, wanted {parent_dir}"); failures += 1
            if not (Path(child_wd) / ".env").exists() or Path(child_wd) == parent_dir.resolve():
                # The child shares the parent's directory here, so the parent's
                # .env is simply there; what must never happen is a copy made
                # into some other directory. There is no other directory now.
                ok("no .env copied anywhere (child shares the parent's dir)")
            else:
                fail("child working dir unexpectedly has a .env"); failures += 1
    finally:
        sa.httpx.AsyncClient = real_client  # type: ignore[assignment]

    return failures


async def _working_dir_e2e(tool: SubagentTool, td: Path) -> int:
    """working_dir: explicit dir wins, relative resolves, missing refused, omitted inherits."""
    transport, real_client, patched = _asgi_patch()

    section("working_dir")
    failures = 0
    parent_dir = td / "wd_parent"
    parent_dir.mkdir()
    other = td / "elsewhere"
    other.mkdir()
    (other / "marker.txt").write_text("here", encoding="utf-8")

    import app.adapters.tools.subagent as sa
    try:
        sa.httpx.AsyncClient = patched  # type: ignore[assignment]
        async with real_client(transport=transport, base_url="http://test") as c:
            agent_id = await _ensure_agent(c)
            r = await c.post("/api/v1/sessions", json={
                "agent_id": agent_id, "source_dir": str(parent_dir)})
            assert r.status_code == 201, (r.status_code, r.text)
            parent_id = r.json()["id"]

            # 1) explicit working_dir -> that exact directory
            tool.session_id = parent_id
            tool.working_dir = str(parent_dir)
            out = await tool.execute(agent_id=agent_id, task="t1",
                                     description="explicit", working_dir=str(other))
            child_id = _child_id(out)
            if child_id:
                child = (await c.get(f"/api/v1/sessions/{child_id}")).json()
                if Path(child["working_dir"]) == other.resolve():
                    ok("explicit working_dir is used as-is")
                else:
                    fail(f"working_dir={child['working_dir']!r}, wanted {other}"); failures += 1
            else:
                fail(f"no child id in: {out}"); failures += 1

            # 2) relative working_dir resolves against the caller's dir
            tool.working_dir = str(td)
            out = await tool.execute(agent_id=agent_id, task="t2",
                                     description="relative", working_dir="elsewhere")
            child_id = _child_id(out)
            if child_id:
                child = (await c.get(f"/api/v1/sessions/{child_id}")).json()
                if Path(child["working_dir"]) == other.resolve():
                    ok("relative working_dir resolves against the caller's dir")
                else:
                    fail(f"relative resolved to {child['working_dir']!r}"); failures += 1
            else:
                fail(f"no child id in: {out}"); failures += 1

            # 3) a missing directory is refused before any session is created
            before = len((await c.get("/api/v1/sessions")).json())
            out = await tool.execute(agent_id=agent_id, task="t3",
                                     working_dir=str(td / "does-not-exist"))
            after = len((await c.get("/api/v1/sessions")).json())
            if out.startswith("Error:") and "does not exist" in out:
                ok(f"missing working_dir refused: {out.splitlines()[0][:60]}")
            else:
                fail(f"missing working_dir not refused: {out[:120]}"); failures += 1
            if before == after:
                ok("no session was created for the refused call")
            else:
                fail(f"a session leaked: {before} -> {after}"); failures += 1

            # 4) omitting working_dir still inherits the caller's directory
            tool.working_dir = str(parent_dir)
            out = await tool.execute(agent_id=agent_id, task="t4", description="inherit")
            child_id = _child_id(out)
            if child_id:
                child = (await c.get(f"/api/v1/sessions/{child_id}")).json()
                if Path(child["working_dir"]) == parent_dir.resolve():
                    ok("omitted working_dir still inherits the caller's")
                else:
                    fail(f"inherit gave {child['working_dir']!r}"); failures += 1
            else:
                fail(f"no child id in: {out}"); failures += 1
    finally:
        sa.httpx.AsyncClient = real_client  # type: ignore[assignment]

    return failures


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    sys.exit(asyncio.run(main()))
