"""Offline checks: compressing a session its last turn left in ERROR.

A failed turn marks the session ERROR (CAgent's FAILED). That is not "busy":
the records are complete, so a manual compression of them is safe, and the
frontend allows multi-select compression in that state. compress_session
accepts IDLE and FAILED and refuses RUNNING; a compression that changes
nothing (skipped, failed) hands the session back in the state it found, so a
failure the user was told about is not silently erased.

Covers:
  - an ERROR session compresses; the state becomes WAITING_USER afterwards
  - a skipped compression on an ERROR session keeps ERROR
  - a failed compression on an ERROR session keeps ERROR (and says why)
  - a RUNNING session is still refused with 409
  - an ERROR session with nothing to compress keeps ERROR

Run from backend/:  python scripts/test_compress_error_state.py
"""
import asyncio
import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone

import _common  # noqa: F401 — sets sys.path + logging

from fastapi import HTTPException

import app.adapters.cagent_adapter as cagent_adapter_module
from app.adapters.registry import AdapterRegistry
from app.core.session_runtime import build_runner
from app.db.mock import MockMemoryDatabase
from app.models.domain import AgentTemplate, AgentType, MessageRole, SessionStatus
from app.routers.sessions import CompressRequest, compress_session

from _common import fail, ok, section

FAILURES: list[str] = []


def check(condition: bool, label: str) -> None:
    if condition:
        ok(label)
    else:
        fail(label)
        FAILURES.append(label)


def mark(turn_id: str) -> str:
    return json.dumps({"name": "turn_end", "metadata": {
        "turn_id": turn_id, "stop_reason": "completed", "turn_compression_applied": False,
        "num_tokens": None, "token_count_is_estimate": True, "token_count_error": None,
        "usage": []}, "content": ""})


def failed_mark(turn_id: str) -> str:
    return json.dumps({"name": "turn_end", "metadata": {
        "turn_id": turn_id, "stop_reason": "failed", "turn_compression_applied": False,
        "num_tokens": None, "token_count_is_estimate": True, "token_count_error": None,
        "usage": [], "error": {"type": "RuntimeError", "message": "gateway down", "step": 1}},
        "content": ""})


async def main() -> int:
    db = MockMemoryDatabase()
    calls = {"summaries": 0, "fail_summary": False}

    async def model(*, messages, tools, tool_choice=None):
        last = messages[-1].get("content") if messages else ""
        if isinstance(last, str) and "SUM" in str(last):
            calls["summaries"] += 1
            if calls["fail_summary"]:
                # Longer than the input: CAgent rejects a summary that does not
                # shrink the context and records ctx.compression_error.
                return {"content": "BLOW UP " * 400}
            return {"content": "SUMMARY"}
        return {"content": "ok"}

    original = cagent_adapter_module._make_model
    cagent_adapter_module._make_model = lambda client, name: model
    registry = AdapterRegistry()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            agent = await db.create_agent(AgentTemplate(
                name="errored", description="", agent_type=AgentType.TOOL_USE,
                system_prompt="You are a test agent.", tool_names=[], config={},
                openai_model="test-model"))
            await db.create_session(agent.id, working_dir=tmp, session_id="s")
            base = datetime(2026, 11, 16, 2, 0, tzinfo=timezone.utc)

            async def turn(text, at, *, failed=False):
                await db.add_message("s", MessageRole.USER, text, created_at=at)
                await db.add_message("s", MessageRole.AGENT, json.dumps(
                    {"role": "assistant", "content": f"re {text}"}), created_at=at + timedelta(seconds=1))
                await db.add_message("s", MessageRole.MARK,
                                     failed_mark(f"t-{text}") if failed else mark(f"t-{text}"),
                                     created_at=at + timedelta(seconds=2))

            await turn("old", base)
            await turn("mid", base + timedelta(hours=3))
            await turn("new", base + timedelta(hours=6), failed=True)
            await build_runner(await db.get_session("s"), agent, db, registry)

            async def status() -> SessionStatus:
                return (await db.get_session("s")).status

            section("a failed turn leaves the session in ERROR")
            await db.update_session_status("s", SessionStatus.ERROR)
            check(await status() == SessionStatus.ERROR, "session starts in ERROR")

            section("compressing an ERROR session")
            r = await compress_session("s", CompressRequest(instruction="SUM mid"),
                                       db=db, registry=registry)
            check(r.get("status") == "compressed", f"compression ran ({r})")
            check(await status() == SessionStatus.WAITING_USER,
                  f"state released to WAITING_USER after a real compression ({await status()})")

            section("a skipped compression keeps ERROR")
            await db.update_session_status("s", SessionStatus.ERROR)
            # Nothing after the first turn? Compress again: the second turn is
            # all that is left, so ask for a range that starts too late.
            far_future = datetime.now(timezone.utc) + timedelta(days=1)
            r = await compress_session("s", CompressRequest(since=far_future),
                                       db=db, registry=registry)
            check(r.get("status") == "skipped", f"nothing to compress ({r})")
            check(await status() == SessionStatus.ERROR,
                  f"a skipped compression leaves ERROR alone ({await status()})")

            section("a failed compression keeps ERROR")
            # The successful compression above covered everything; add a turn so
            # this one has history to work on and can fail on the summary.
            await turn("fresh", datetime.now(timezone.utc) + timedelta(minutes=1))
            calls["fail_summary"] = True
            r = await compress_session("s", CompressRequest(instruction="SUM everything"),
                                       db=db, registry=registry)
            check(r.get("status") == "failed", f"summary failure reported ({r})")
            check(await status() == SessionStatus.ERROR,
                  f"a failed compression leaves ERROR alone ({await status()})")
            calls["fail_summary"] = False

            section("a RUNNING session is still refused")
            await db.update_session_status("s", SessionStatus.RUNNING)
            try:
                await compress_session("s", CompressRequest(instruction="SUM x"),
                                       db=db, registry=registry)
            except HTTPException as e:
                check(e.status_code == 409, f"RUNNING -> 409 ({e.status_code})")
            else:
                check(False, "RUNNING was accepted")
            check(await status() == SessionStatus.RUNNING,
                  f"a refused compression does not change RUNNING ({await status()})")
    finally:
        cagent_adapter_module._make_model = original
        for sid in list(getattr(registry, "_runners", {})):
            await registry.remove(sid)
    if FAILURES:
        print(f"\n{len(FAILURES)} CHECK(S) FAILED")
        return 1
    print("\nALL ERROR-STATE COMPRESSION CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
