"""Offline checks: a joined fork-dispatch branch gives its runner back.

A branch is finished once its result is joined into the source; until this
reclaim existed its runner sat in the registry until the process restarted,
pinning the adapter, its tool instances, and whatever OS resources those own
(Node subprocess, xhs worker thread and client).

Covers:
  - the branch runner is dropped after the join, the source's is not
  - its adapter was stopped (tools released), not merely unregistered
  - the persisted branch is intact: rows, join marker, readable through the API
  - sending it a message later rehydrates a fresh runner and runs the turn
  - a branch with an attached subscriber, or with a turn still queued, is kept
  - a failed branch is joined and reclaimed like any other

Run from backend/:  python scripts/test_branch_reclaim.py
"""
import asyncio
import sys
import tempfile
from pathlib import Path

import _common  # noqa: F401 — sets sys.path + logging

import app.adapters.cagent_adapter as cagent_adapter_module
from app.adapters.registry import AdapterRegistry
from app.core.branch_join import is_branch_summary
from app.core.session_runtime import build_runner, reclaim_branch
from app.db.mock import MockMemoryDatabase
from app.models.domain import AgentTemplate, AgentType, MessageRole
from app.routers.sessions import ForkDispatchRequest, PostMessageRequest, fork_dispatch, get_session, post_message

from _common import fail, ok, section

FAILURES: list[str] = []


def check(condition: bool, label: str) -> None:
    if condition:
        ok(label)
    else:
        fail(label)
        FAILURES.append(label)


async def wait_for(predicate, timeout=15.0) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if await predicate():
            return True
        await asyncio.sleep(0.02)
    return False


def last_user(messages) -> str:
    users = [m for m in messages if m["role"] == "user"]
    content = users[-1].get("content") if users else ""
    return content if isinstance(content, str) else ""


def live(registry: AdapterRegistry, session_id: str) -> bool:
    try:
        registry.get(session_id)
        return True
    except KeyError:
        return False


async def main() -> int:
    db = MockMemoryDatabase()
    hold = asyncio.Event()

    async def model(*, messages, tools, tool_choice=None):
        text = last_user(messages)
        if text.startswith("hold "):
            await hold.wait()
        if text == "boom":
            raise RuntimeError("model down")
        return {"content": f"done: {text}"}

    original = cagent_adapter_module._make_model
    cagent_adapter_module._make_model = lambda client, name: model
    registry = AdapterRegistry()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            agent = await db.create_agent(AgentTemplate(
                name="reclaim-test", description="", agent_type=AgentType.TOOL_USE,
                system_prompt="You are a test agent.", tool_names=[],
                config={}, openai_model="test-model",
            ))
            source = await db.create_session(agent.id, working_dir=tmp, session_id="src")
            await build_runner(source, agent, db, registry)

            section("a joined branch releases its runner")
            dispatched = await fork_dispatch("src", ForkDispatchRequest(
                messages=["task a", "boom"]), db=db, registry=registry)
            branch_ids = [b["session_id"] for b in dispatched["branches"]]
            first, failed = branch_ids
            first_adapter = registry.get(first)._adapter
            check(first_adapter.is_alive, "the branch runs with a live adapter")

            async def joined(sid):
                return bool((await db.get_session(sid)).joined_message_id)

            check(await wait_for(lambda: joined(first)), "the branch joined")
            check(await wait_for(lambda: joined(failed)), "the failed branch joined too")

            check(not live(registry, first),
                  "the joined branch is no longer in the registry")
            check(not live(registry, failed),
                  "the failed branch is reclaimed as well")
            check(live(registry, "src"), "the source keeps its runner")
            check(not first_adapter.is_alive,
                  "its adapter was stopped (tools, subprocesses and clients released)")

            section("the branch survives in the database")
            row = await db.get_session(first)
            check(row.id == first and row.joined_message_id,
                  "the session row and its join marker are intact")
            own = await db.get_own_messages(first)
            check(any(m.role == MessageRole.AGENT and "done: task a" in m.content for m in own),
                  "its own messages are still there")
            source_rows = [m for m in await db.get_own_messages("src") if is_branch_summary(m)]
            check(len(source_rows) == 1,
                  f"the good result joined into the source's context ({len(source_rows)})")
            every = [m for m in await db.get_own_messages("src", include_deleted=True)
                     if is_branch_summary(m)]
            check(len(every) == 2 and any(m.deleted_at for m in every),
                  "the failed result is joined but kept out of context, as before")
            shown = await get_session(first, db=db)
            check(shown.id == first, "GET still reads the branch")

            section("messaging a reclaimed branch rebuilds it")
            reply = await post_message(first, PostMessageRequest(content="again"),
                                       db=db, registry=registry)
            check(reply["status"] == "queued", "the message is queued on a fresh runner")
            rebuilt = registry.get(first)
            check(rebuilt is not None, "a new runner was built for the branch")

            async def idle():
                return not rebuilt.is_busy

            check(await wait_for(idle), "the rebuilt turn finishes")
            own = await db.get_own_messages(first)
            check(any("done: again" in m.content for m in own),
                  "the new turn's reply is persisted")
            await registry.remove(first)

            section("a watched branch is kept")
            hold.clear()
            held = await fork_dispatch("src", ForkDispatchRequest(messages=["hold on"]),
                                       db=db, registry=registry)
            watch_id = held["branches"][0]["session_id"]
            watched = registry.get(watch_id)
            async with watched.subscribe() as events:
                hold.set()
                check(await wait_for(lambda: joined(watch_id)), "the watched branch joined")
                check(live(registry, watch_id),
                      "a branch with an attached subscriber keeps its runner")
                check(watched.has_subscribers, "the runner reports its subscriber")
            hold.set()

            section("a branch with a queued turn is kept")
            busy = await fork_dispatch("src", ForkDispatchRequest(messages=["task b"]),
                                       db=db, registry=registry)
            busy_id = busy["branches"][0]["session_id"]
            runner = registry.get(busy_id)
            await runner.submit("still working")
            removed = await reclaim_branch(busy_id, registry)
            check(not removed and live(registry, busy_id),
                  "reclaim_branch refuses a branch with work queued")
            async def drained():
                return not runner.is_busy

            check(await wait_for(drained), "the queued turn drains")
            await asyncio.sleep(0.2)
            await registry.remove(busy_id)

            await registry.remove("src")
    finally:
        cagent_adapter_module._make_model = original

    if FAILURES:
        print(f"\n{len(FAILURES)} CHECK(S) FAILED")
        return 1
    ok("ALL BRANCH RECLAIM CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
