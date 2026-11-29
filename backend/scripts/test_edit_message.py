"""Offline test for PATCH /sessions/{id}/messages/{message_id} (manual edits).

Runs a CAgent session against the in-memory mock database with a scripted
model, edits rows through the router function and checks:
  - user input / agent reply edits: the old row is soft-deleted (edited_to),
    the copy takes its place (same created_at, edit_from, edited_at), the
    next turn's model sees the new text, a reply keeps its tool_calls;
  - a branch made before an edit keeps the old version;
  - range and whole-history summaries: the model sees the edited summary,
    expanding it still returns what the original covered, and the boundary
    metadata (replaced_message_ids / through_message_id) survives;
  - locate follows edited_to from an old id;
  - refusals: while running, borrowed rows, tool results, internal marks,
    empty text.

Run from backend/:  python scripts/test_edit_message.py
"""
import asyncio
import json
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

import _common  # noqa: F401 — sets sys.path + logging

from fastapi import HTTPException

import app.adapters.cagent_adapter as cagent_adapter_module
from app.adapters.registry import AdapterRegistry
from app.core.session_runtime import build_runner
from app.db.mock import MockMemoryDatabase
from app.models.domain import AgentTemplate, AgentType, MessageRole, SessionStatus
from app.routers.sessions import (
    EditMessageRequest, _create_derived_session, compressed_messages, edit_message,
    get_messages, locate_message,
)

from _common import ok, fail, section
from test_cagent_adapter import collect_until_done, summary_instruction
from test_delete_message import wire_text


async def main() -> int:
    section("edit message: user / reply / summaries")
    db = MockMemoryDatabase()
    seen: list[list[dict]] = []

    async def model(*, messages, tools, tool_choice=None):
        instruction = summary_instruction(messages)
        if instruction.startswith("RANGE"):
            return {"content": "RANGE SUMMARY"}
        if instruction.startswith("SUM"):
            return {"content": "SESSION SUMMARY"}
        seen.append(messages)
        last = messages[-1]
        if last["role"] == "user" and "use tool" in str(last.get("content")):
            return {"content": "reading", "tool_calls": [
                {"id": f"call-{len(seen)}", "name": "read", "arguments": {"file_path": "a.txt"}}]}
        return {"content": f"answer {len(seen)}"}

    original = cagent_adapter_module._make_model
    cagent_adapter_module._make_model = lambda client, name: model
    registry = AdapterRegistry()
    passed = True

    def check(cond, good, bad):
        nonlocal passed
        if cond:
            ok(good)
        else:
            fail(bad)
            passed = False

    with tempfile.TemporaryDirectory() as tmp:
        wd = Path(tmp)
        (wd / "a.txt").write_text("file body", encoding="utf-8")
        try:
            agent = await db.create_agent(AgentTemplate(
                name="edit-test", description="edit test agent",
                agent_type=AgentType.TOOL_USE, system_prompt="You are a test agent.",
                tool_names=["read"], config={"engine": "cagent"}, openai_model="test-model",
            ))
            session = await db.create_session(agent.id, working_dir=str(wd), session_id="s-edit")
            await build_runner(session, agent, db, registry)
        finally:
            cagent_adapter_module._make_model = original

        async def turn(text):
            current = registry.get(session.id)

            async def approve(event):
                await current.resolve_decision(json.loads(event.data)["call_id"], True)

            async def consume():
                async with current.subscribe() as events:
                    return await collect_until_done(events, on_confirm=approve)
            await current.submit(text)
            await asyncio.wait_for(consume(), 15)
            for _ in range(100):
                if not current.is_busy:
                    break
                await asyncio.sleep(0.01)

        async def edit(message_id, text, sid=None):
            cagent_adapter_module._make_model = lambda client, name: model
            try:
                return await edit_message(sid or session.id, message_id,
                                          EditMessageRequest(content=text), db=db, registry=registry)
            finally:
                cagent_adapter_module._make_model = original

        async def expect_status(code, message_id, text="x", sid=None, what=""):
            try:
                await edit(message_id, text, sid)
            except HTTPException as e:
                check(e.status_code == code, f"refused {what} ({code})",
                      f"{what}: got {e.status_code} ({e.detail}), wanted {code}")
                return
            check(False, "", f"{what}: edit was accepted")

        try:
            await turn("hello one")
            await turn("please use tool")
            await turn("hello three")
            rows = await db.get_messages(session.id)
            user_one = next(m for m in rows if m.role == MessageRole.USER and m.content == "hello one")
            tool_reply = next(m for m in rows if m.role == MessageRole.AGENT
                              and json.loads(m.content).get("tool_calls"))
            calls = json.loads(tool_reply.content)["tool_calls"]

            # A branch made before any edit: it must keep the old versions.
            early = await _create_derived_session(
                await db.get_session(session.id), db, registry, title="before edit",
                cutoff=rows[-1].created_at + timedelta(seconds=1))
            await registry.remove(early.id)

            # 1. User input.
            new_user = await edit(user_one.id, "hello EDITED")
            all_rows = await db.get_messages(session.id, include_deleted=True)
            old = next(m for m in all_rows if m.id == user_one.id)
            check(old.deleted_at is not None and old.metadata.get("edited_to") == new_user.id
                  and new_user.created_at == user_one.created_at
                  and new_user.metadata.get("edit_from") == user_one.id
                  and new_user.metadata.get("edited_at"),
                  "user edit: old row soft-deleted with edited_to; copy in place with edit_from/edited_at",
                  f"user edit rows: old={old.metadata} new={new_user.metadata}")
            live = await db.get_messages(session.id)
            check(live.index(next(m for m in live if m.id == new_user.id)) == 0,
                  "edited copy keeps its position", f"order: {[m.content[:20] for m in live]}")

            # 2. Reply with tool calls: text changes, calls stay.
            new_reply = await edit(tool_reply.id, "reading (edited)")
            payload = json.loads(new_reply.content)
            check(payload.get("content") == "reading (edited)" and payload.get("tool_calls") == calls,
                  "reply edit replaces the text and keeps tool_calls",
                  f"reply payload: {payload}")

            # 3. Edit of an edit chains.
            newer_user = await edit(new_user.id, "hello EDITED TWICE")
            check(newer_user.metadata.get("edit_from") == new_user.id,
                  "editing an edited row chains edit_from", f"{newer_user.metadata}")

            seen.clear()
            await turn("after edits")
            text = wire_text(seen[0])
            check(any("hello EDITED TWICE" in t for t in text)
                  and not any(t == "user:hello one" or t == "user:hello EDITED" for t in text)
                  and any("reading (edited)" in t for t in text)
                  and any(t.startswith("tool:") for t in text),
                  "the next turn's model sees the edited texts (tool pair intact)",
                  f"model input: {text}")

            # 4. The branch made before the edits keeps the old versions.
            branch_rows = await db.get_messages(early.id)
            contents = [m.content for m in branch_rows]
            check("hello one" in contents
                  and not any("EDITED" in c for c in contents)
                  and any(m.id == tool_reply.id for m in branch_rows)
                  and not any(m.id in (new_reply.id, new_user.id, newer_user.id) for m in branch_rows),
                  "a branch made before the edit still sees the original rows",
                  f"branch rows: {contents}")
            check(not any(m.metadata.get("edited_to") for m in branch_rows),
                  "revived originals in the branch drop edited_to",
                  "branch originals still carry edited_to")

            # 5. Locate follows edited_to.
            spot = await locate_message(db, session.id, user_one.id)
            check(spot["message_id"] == newer_user.id and not spot["deleted"],
                  "locate redirects an edited-away id to the current row", f"locate: {spot}")

            # 6. Range summary (a user row): edit, then it still expands.
            await turn("range a")
            await turn("range b")
            rows = await db.get_messages(session.id)
            first = next(m for m in rows if m.content == "range a")
            last_reply = [m for m in rows if m.role == MessageRole.AGENT][-1]
            result = await asyncio.wait_for(registry.get(session.id).compress(
                instruction="RANGE", span=(first.id, last_reply.id)), 15)
            check(result.get("status") == "compressed", "range compression ran", f"range: {result}")
            rows = await db.get_messages(session.id)
            range_summary = next(m for m in rows if m.metadata.get("cagent_name") == "range_summary")
            covered_before = {m.id for m in await compressed_messages(db, session.id, range_summary.id)}
            new_range = await edit(range_summary.id, "RANGE SUMMARY (edited)")
            covered_after = {m.id for m in await compressed_messages(db, session.id, new_range.id)}
            check(covered_before and covered_after == covered_before,
                  "an edited range summary still expands to what it replaced",
                  f"covered before={covered_before} after={covered_after}")
            check(new_range.metadata.get("replaced_message_ids")
                  == range_summary.metadata.get("replaced_message_ids")
                  and new_range.metadata.get("cagent_name") == "range_summary",
                  "range summary keeps cagent_name and replaced_message_ids",
                  f"range metadata: {new_range.metadata}")
            covered_row = next(iter(covered_before))
            spot = await locate_message(db, session.id, covered_row)
            check(spot["expand"] == [new_range.id],
                  "locate of a compressed row expands the edited summary", f"locate: {spot}")

            # 7. Whole-history summary (compression_completed mark). One more
            # turn first: compress_session skips the newest turn, and a live
            # range summary left after its boundary trips a CAgent bug (the
            # token-count candidate mark has no id; context.model_messages
            # reads message["id"]), unrelated to edits.
            await turn("before session compression")
            result = await asyncio.wait_for(registry.get(session.id).compress(instruction="SUM"), 15)
            check(result.get("status") == "compressed", "session compression ran", f"session: {result}")
            rows = await db.get_messages(session.id)
            mark = next(m for m in rows if m.role == MessageRole.MARK
                        and json.loads(m.content).get("name") == "compression_completed")
            covered_before = {m.id for m in await compressed_messages(db, session.id, mark.id)}
            new_mark = await edit(mark.id, "SESSION SUMMARY (edited)")
            new_payload = json.loads(new_mark.content)
            old_payload = json.loads(mark.content)
            check(new_payload["content"] == "SESSION SUMMARY (edited)"
                  and new_payload["metadata"] == old_payload["metadata"]
                  and new_payload["name"] == "compression_completed",
                  "session summary edit keeps through_message_id / compression_id",
                  f"mark payload: {new_payload}")
            covered_after = {m.id for m in await compressed_messages(db, session.id, new_mark.id)}
            check(covered_before and covered_after == covered_before,
                  "an edited session summary still expands to what it replaced",
                  f"covered before={len(covered_before)} after={len(covered_after)}")
            transcript = await get_messages(session.id, include_compression=True, db=db)
            check([m.id for m in transcript][:1] == [new_mark.id],
                  "transcript shows the edited summary", f"{[m.id for m in transcript]}")

            seen.clear()
            await turn("after summary edit")
            text = wire_text(seen[0])
            check(any("SESSION SUMMARY (edited)" in t for t in text)
                  and not any(t == "user:SESSION SUMMARY" for t in text),
                  "the model sees the edited session summary", f"model input: {text}")

            # 8. Refusals.
            rows = await db.get_messages(session.id)
            last_user = [m for m in rows if m.role == MessageRole.USER][-1]
            await db.update_session_status(session.id, SessionStatus.RUNNING)
            await expect_status(409, last_user.id, what="edit while RUNNING")
            await db.update_session_status(session.id, SessionStatus.WAITING_USER)
            turn_end = next(m for m in rows if m.role == MessageRole.MARK
                            and json.loads(m.content).get("name") == "turn_end")
            await expect_status(400, turn_end.id, what="turn_end mark")
            tool_rows = [m for m in await db.get_messages(early.id) if m.role == MessageRole.TOOL]
            await expect_status(400, tool_rows[0].id, sid=early.id, what="borrowed row in a branch")
            await expect_status(422, last_user.id, text="   ", what="empty text")
            await expect_status(404, user_one.id, what="already edited-away row")
            await turn("use tool again")
            tool_row = [m for m in await db.get_messages(session.id) if m.role == MessageRole.TOOL][-1]
            await expect_status(400, tool_row.id, what="tool result")
        finally:
            await registry.remove(session.id)

    if passed:
        ok("ALL EDIT MESSAGE TESTS PASSED")
        return 0
    fail("SOME EDIT MESSAGE TESTS FAILED")
    return 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
