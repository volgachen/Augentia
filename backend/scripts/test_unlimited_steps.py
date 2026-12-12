"""Offline checks for max_steps = null: no step limit.

Fully isolated: DB_TYPE=sqlite on a temp file, AUGENTIA_HOME in a temp dir,
mock database, scripted model — no network, never touches backend/.env's real
database.

With max_steps null (or left out) a turn is not stopped for its step count.
This needs CAgent to accept MAX_STEPS = None; against a CAgent without it the
turn fails with "max_steps must be a positive integer" and this script reports
that as the failure.

Covers:
  - a session with no max_steps anywhere runs past 50 steps and ends only when
    the model stops calling tools (stop_reason "completed")
  - the session config setting max_steps to null lifts the agent template's limit
  - a template's own max_steps (12 / 16 / 22) still ends the turn there
  - a turn override still caps one turn

Run from backend/:  python scripts/test_unlimited_steps.py
"""
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="augentia-unlimited-"))
# Must be set before _common loads .env (load_dotenv does not override).
os.environ["DB_TYPE"] = "sqlite"
os.environ["SQLITE_PATH"] = str(_TMP / "test.db")
os.environ["AUGENTIA_HOME"] = str(_TMP / "home")
os.environ["AUGENTIA_AUTH_ENABLED"] = "false"

import _common  # noqa: E402,F401 — sys.path + logging
from _common import fail, info, ok, section  # noqa: E402

from app.adapters.cagent_adapter import CAgentAdapter  # noqa: E402
from app.db.mock import MockMemoryDatabase  # noqa: E402
from app.models.domain import AgentTemplate, AgentType, MessageRole  # noqa: E402

FAILURES: list[str] = []

AGENT_ID = "agent-unlimited"
# Comfortably past the old default of 50.
LONG_TURN_STEPS = 60


def check(condition: bool, label: str) -> None:
    if condition:
        ok(label)
    else:
        fail(label)
        FAILURES.append(label)


def tool_loop_model(calls: list[int], stop_after: int | None = None):
    """Calls the read tool on every step; the turn ends by its step limit,
    or once `stop_after` calls were made (then it replies in words)."""
    async def model(*, messages, tools, tool_choice=None):
        calls.append(1)
        if stop_after is not None and len(calls) >= stop_after:
            return {"content": "done"}
        return {"tool_calls": [{"id": f"c{len(calls)}", "name": "read",
                                "arguments": {"file_path": "notes.txt"}}]}
    return model


async def run_turn(adapter, text, overrides=None) -> str:
    """Run one turn to the end; returns its stop reason.

    The reason is on the turn_end mark the loop saves (a mark row's content is
    JSON {"name", "metadata", "content"}), not on the DONE event.
    """
    await adapter.send(text, turn_overrides=overrides)
    async for _ in adapter.stream():
        pass
    rows = await adapter._db.get_messages(adapter.session_id)
    marks = [m for m in rows if m.role == MessageRole.MARK]
    payload = json.loads(marks[-1].content) if marks else {}
    return (payload.get("metadata") or {}).get("stop_reason", "")


async def new_session(db, wd, session_id, config, model):
    session = await db.create_session(AGENT_ID, working_dir=str(wd), session_id=session_id)
    adapter = CAgentAdapter(db=db, tool_names=["read"], session_id=session.id, working_dir=str(wd),
                            config={"tool_approvals": {"read": False}, **config},
                            model_callable=model)
    await adapter.start("test")
    return adapter


async def main() -> None:
    db = MockMemoryDatabase()
    await db.create_agent(AgentTemplate(
        id=AGENT_ID, name="unlimited", description="", agent_type=AgentType.TOOL_USE,
        system_prompt="test", tool_names=["read"], config={}, openai_model="test-model",
    ))
    wd = _TMP / "wd"
    wd.mkdir(parents=True, exist_ok=True)
    (wd / "notes.txt").write_text("hello", encoding="utf-8")

    section("no max_steps anywhere: the turn is not stopped for its step count")
    calls: list[int] = []
    adapter = await new_session(db, wd, "s-unlimited", {}, tool_loop_model(calls, stop_after=LONG_TURN_STEPS))
    check(adapter._agent_cls.MAX_STEPS is None, "the session's agent class has MAX_STEPS None")
    try:
        reason = await run_turn(adapter, "go")
    finally:
        await adapter.stop()
    check(len(calls) >= LONG_TURN_STEPS,
          f"a turn with no step limit made {len(calls)} model calls (wanted at least {LONG_TURN_STEPS})")
    check(reason == "completed",
          f"the turn ended with stop_reason=completed, not step_limit (got {reason!r})")
    rows = await db.get_messages("s-unlimited")
    results = [m for m in rows if m.role == MessageRole.TOOL]
    check(len(results) == len(calls) - 1,
          f"every step but the last ran its tool ({len(results)} tool results for {len(calls)} calls)")

    section("session config max_steps=null lifts the agent template's limit")
    # What build_adapter resolves for a session whose config.json sets the key
    # to null over a template with max_steps=16.
    from app.core.session_runtime import _with_agent_keys
    resolved = _with_agent_keys({"max_steps": None}, AgentTemplate(
        id="t", name="t", description="", agent_type=AgentType.TOOL_USE, system_prompt="",
        config={"max_steps": 16}), ("max_steps",))
    check(resolved["max_steps"] is None, "the session's null hides the template's 16")
    calls = []
    adapter = await new_session(db, wd, "s-null-over-16", resolved,
                                tool_loop_model(calls, stop_after=55))
    check(adapter._agent_cls.MAX_STEPS is None, "the class built from it has MAX_STEPS None")
    try:
        reason = await run_turn(adapter, "go")
    finally:
        await adapter.stop()
    check(len(calls) == 55 and reason == "completed",
          f"the turn ran past the template's 16: {len(calls)} calls, stop_reason={reason!r}")

    section("a template's own max_steps still ends the turn there")
    for limit in (12, 16, 22):
        calls = []
        adapter = await new_session(db, wd, f"s-limit-{limit}", {"max_steps": limit}, tool_loop_model(calls))
        check(adapter._agent_cls.MAX_STEPS == limit, f"template max_steps={limit} -> MAX_STEPS {limit}")
        try:
            reason = await run_turn(adapter, "go")
        finally:
            await adapter.stop()
        check(len(calls) == limit, f"max_steps={limit} made exactly {limit} model calls (got {len(calls)})")
        check(reason == "step_limit", f"max_steps={limit} ends with stop_reason=step_limit (got {reason!r})")

    section("turn_overrides still cap a single turn of an unlimited session")
    calls = []
    adapter = await new_session(db, wd, "s-override", {}, tool_loop_model(calls))
    try:
        reason = await run_turn(adapter, "one", {"max_steps": 5})
        first = len(calls)
        reason2 = await run_turn(adapter, "two", {"max_steps": 7})
        second = len(calls) - first
    finally:
        await adapter.stop()
    check(first == 5 and reason == "step_limit",
          f"turn override max_steps=5 stopped that turn at 5 (calls={first}, {reason!r})")
    check(second == 7 and reason2 == "step_limit",
          f"the next turn's own max_steps=7 applied (calls={second}, {reason2!r})")


if __name__ == "__main__":
    started = time.time()
    asyncio.run(main())
    info(f"ran in {time.time() - started:.1f}s")
    if FAILURES:
        print(f"\n{len(FAILURES)} CHECK(S) FAILED")
        sys.exit(1)
    print("\nALL UNLIMITED-STEPS CHECKS PASSED")
