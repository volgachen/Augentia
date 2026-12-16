"""Offline check: an edited range_summary folded into a later range_summary.

Scenario:
  turn A (h0)  turn B (h10)  turn C (h20)
  compress(since=h10)  -> range summary S1 "FIRST RANGE" (covers B, C)
  edit S1 -> "FIRST RANGE (edited)"      (old S1 soft-deleted with edited_to)
  turn D (h30)
  compress(since=h10)  -> S1(edited) + D folded into S2 "MERGED"

Checks:
  - the edited copy (new id) is what the merge sees, so the merge succeeds
  - MERGED covers from h10 (inherits the edited summary's since)
  - what MERGED replaced includes the edited copy, not the stale old S1 row
  - expanding MERGED shows B, C, D and the edited summary text, not the old one
  - the next turn's model sees only A, "re A", MERGED

Run from backend/:  python scripts/test_edit_then_merge_range.py
"""
import asyncio
import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone

import _common  # noqa: F401 — sets sys.path + logging

from app.adapters.registry import AdapterRegistry
from app.core.session_runtime import build_runner
from app.db.mock import MockMemoryDatabase
from app.models.domain import (AgentTemplate, AgentType, MessageRole, SessionStatus)
from app.routers.sessions import (CompressRequest, EditMessageRequest, compressed_messages,
                                  compress_session, edit_message, locate_message)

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


T0 = datetime(2026, 11, 16, 0, 0, tzinfo=timezone.utc)


async def main() -> int:
    db = MockMemoryDatabase()
    summarized: list[list[dict]] = []
    seen: list[list[dict]] = []

    async def model(*, messages, tools, tool_choice=None):
        last = messages[-1].get("content") if messages else ""
        if isinstance(last, str) and last.startswith("SUM"):
            summarized.append(messages)
            return {"content": "MERGED"}
        seen.append(messages)
        return {"content": "ok"}

    import app.adapters.cagent_adapter as cagent_adapter_module
    original = cagent_adapter_module._make_model
    cagent_adapter_module._make_model = lambda client, name: model
    registry = AdapterRegistry()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            agent = await db.create_agent(AgentTemplate(
                name="edit-merge", description="", agent_type=AgentType.TOOL_USE,
                system_prompt="You are a test agent.", tool_names=[], config={},
                openai_model="test-model"))
            await db.create_session(agent.id, working_dir=tmp, session_id="s")

            async def turn(text, hours):
                at = T0 + timedelta(hours=hours)
                u = await db.add_message("s", MessageRole.USER, text, created_at=at)
                await db.add_message("s", MessageRole.AGENT, json.dumps(
                    {"role": "assistant", "content": f"re {text}"}), created_at=at + timedelta(seconds=1))
                await db.add_message("s", MessageRole.MARK, mark(f"t-{text}"),
                                     created_at=at + timedelta(seconds=2))
                return u

            await turn("A", 0)
            await turn("B", 10)
            await turn("C", 20)
            await build_runner(await db.get_session("s"), agent, db, registry)
            await db.update_session_status("s", SessionStatus.WAITING_USER)

            section("first range summary")
            r = await compress_session("s", CompressRequest(
                since=T0 + timedelta(hours=5), instruction="SUM"), db=db, registry=registry)
            check(r.get("status") == "compressed" and r.get("kind") == "range",
                  f"first range compression ran ({r})")
            rows = await db.get_messages("s")
            s1 = next(m for m in rows if (m.metadata or {}).get("cagent_name") == "range_summary")
            check(s1.content == "MERGED", f"S1 saved ({s1.content!r})")

            section("edit the range summary")
            s1_edited = await edit_message("s", s1.id, EditMessageRequest(content="MERGED (edited)"),
                                           db=db, registry=registry)
            check(s1_edited.id != s1.id and s1_edited.content == "MERGED (edited)",
                  "edit created a new row with the new text")
            check(s1_edited.created_at == s1.created_at,
                  "edited copy keeps created_at so it stays in place")
            check((s1_edited.metadata or {}).get("replaced_message_ids")
                  == (s1.metadata or {}).get("replaced_message_ids"),
                  "edited copy keeps replaced_message_ids")
            check((s1_edited.metadata or {}).get("since") == (s1.metadata or {}).get("since"),
                  "edited copy keeps metadata.since")
            covered_s1 = {m.id for m in await compressed_messages(db, "s", s1_edited.id)}
            check(covered_s1 == {m.id for m in await db.get_messages("s", include_deleted=True)
                                 if (m.metadata or {}).get("compressed_by") == s1.id},
                  f"edited summary still expands to B, C ({covered_s1})")

            section("fold the edited summary into a new one")
            await turn("D", 30)
            r = await compress_session("s", CompressRequest(
                since=T0 + timedelta(hours=5), instruction="SUM"), db=db, registry=registry)
            check(r.get("status") == "compressed" and r.get("kind") == "range",
                  f"second range compression ran ({r})")
            rows = await db.get_messages("s", include_deleted=True)
            live = [m for m in rows if m.deleted_at is None]
            s2 = next((m for m in live if (m.metadata or {}).get("cagent_name") == "range_summary"), None)
            check(s2 is not None and s2.id not in (s1.id, s1_edited.id),
                  f"a new range summary was written ({s2 and s2.id})")
            if s2 is None:
                return 1
            check(s2.metadata.get("since") == s1.metadata.get("since"),
                  f"MERGED inherits since from the edited summary ({s2.metadata.get('since')})")
            replaced = set(s2.metadata.get("replaced_message_ids") or [])
            check(s1_edited.id in replaced,
                  "replaced_message_ids names the edited copy (the live one)")
            check(s1.id not in replaced,
                  "replaced_message_ids does not name the stale pre-edit row")
            # s1 / s1_edited are snapshots from before this compression (every
            # MockMemoryDatabase read returns a deep copy), so re-read the rows.
            s1_now = next(m for m in rows if m.id == s1.id)
            s1_edited_now = next(m for m in rows if m.id == s1_edited.id)
            check(s1_edited_now.deleted_at is not None
                  and (s1_edited_now.metadata or {}).get("compressed_by") == s2.id,
                  "the edited copy is soft-deleted with compressed_by=S2")
            check((s1_now.metadata or {}).get("edited_to") == s1_edited.id
                  and s1_now.deleted_at is not None,
                  "the pre-edit row stays deleted with edited_to (edit chain intact)")
            expanded = await compressed_messages(db, "s", s2.id)
            expanded_text = [m.content for m in expanded]
            check("MERGED (edited)" in expanded_text and "B" in expanded_text
                  and "C" in expanded_text and "D" in expanded_text and "MERGED" not in expanded_text,
                  f"expanding MERGED shows B, C, D and the edited summary text ({expanded_text})")
            # locate a row B under the merged summary: expand should be [S2]
            b = next(m for m in rows if m.content == "B")
            spot = await locate_message(db, "s", b.id)
            check(spot["expand"] == [s2.id],
                  f"locate B expands S2 only ({spot})")
            # locate the stale S1 id: follows edited_to -> S1_edited -> compressed_by S2
            spot = await locate_message(db, "s", s1.id)
            check(spot["expand"] == [s2.id] and spot["message_id"] == s1_edited.id,
                  f"locate stale S1 follows the edit chain to S2 ({spot})")

            section("the next turn")
            runner = registry.get("s")
            await runner.submit("next")
            for _ in range(200):
                await asyncio.sleep(0.02)
                if not runner.is_busy:
                    break
            # Both roles: "re A" is the assistant's reply, so a user-only list
            # could never hold it.
            order = [(m["role"], m.get("content")) for m in seen[-1]
                     if m["role"] in ("user", "assistant")]
            check(order[:3] == [("user", "A"), ("assistant", "re A"), ("user", "MERGED")],
                  f"the model sees A, re A, then the merged summary ({order})")
    finally:
        cagent_adapter_module._make_model = original
        for sid in list(getattr(registry, "_runners", {})):
            await registry.remove(sid)
    if FAILURES:
        print(f"\n{len(FAILURES)} CHECK(S) FAILED")
        return 1
    print("\nALL EDIT-THEN-MERGE CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
