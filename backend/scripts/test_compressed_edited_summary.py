"""Expanding a range summary that folded in an *edited* earlier summary.

Scenario (see also scripts/test_edit_then_merge_range.py, the same scenario
driven as a standalone check):

    turn A   turn B   turn C
    compress(since after A)        -> S1 "MERGED"       (covers B, C)
    edit S1 -> S1e "MERGED (edited)"                   (S1 deleted, edited_to=S1e)
    turn D
    compress(since after A)        -> S2 "MERGED"       (folds in S1e, covers D)

The rows B, C name S1 (the pre-edit id) in compressed_by; S1e and D name S2.
Expanding S2 must show B, C, D *and* the edited summary text, not just what
S2 replaced directly. locate(B) must open only S2 (the summary actually
shown), and locate(S1) must follow edited_to to S1e under S2.

The tests are plain sync functions driving one asyncio loop each: the repo's
environment has pytest but no pytest-asyncio. Like every script here they go
through _common, so `app.*` resolves to this checkout, not whatever else is
on sys.path.

Run from backend/:  python -m pytest scripts/test_compressed_edited_summary.py -q
"""
import asyncio
import json
from datetime import datetime, timedelta, timezone

import _common  # noqa: F401 — sys.path + .env, so app.* is this checkout

import app.adapters.cagent_adapter as cagent_adapter_module
from app.adapters.registry import AdapterRegistry
from app.core.session_runtime import build_runner
from app.db.mock import MockMemoryDatabase
from app.models.domain import AgentTemplate, AgentType, MessageRole, SessionStatus
from app.routers.sessions import (
    CompressRequest, EditMessageRequest, compressed_messages, compress_session,
    edit_message, locate_message,
)

T0 = datetime(2026, 11, 16, tzinfo=timezone.utc)
SINCE = T0 + timedelta(hours=5)
AGENT = dict(name="edit-merge", description="", agent_type=AgentType.TOOL_USE,
             system_prompt="You are a test agent.", tool_names=[], config={},
             openai_model="test-model")


def _mark(turn_id: str) -> str:
    return json.dumps({"name": "turn_end", "metadata": {
        "turn_id": turn_id, "stop_reason": "completed", "turn_compression_applied": False,
        "num_tokens": None, "token_count_is_estimate": True, "token_count_error": None,
        "usage": []}, "content": ""})


def _wire(text: str) -> str:
    return json.dumps({"role": "assistant", "content": f"re {text}"})


async def _add_turn(db, text: str, hours: int) -> str:
    at = T0 + timedelta(hours=hours)
    user = await db.add_message("s", MessageRole.USER, text, created_at=at)
    await db.add_message("s", MessageRole.AGENT, _wire(text), created_at=at + timedelta(seconds=1))
    await db.add_message("s", MessageRole.MARK, _mark(f"t-{text}"),
                         created_at=at + timedelta(seconds=2))
    return user.id


def _wire_id(rows, text):
    return next(m.id for m in rows.values() if m.role == MessageRole.AGENT and m.content == _wire(text))


class Scenario:
    """The edit-then-merge scenario run through the real router functions."""

    def __init__(self):
        self.db = MockMemoryDatabase()
        self.ids: dict[str, str] = {}
        self.registry = AdapterRegistry()
        self.summarized = 0

    async def model(self, *, messages, tools, tool_choice=None):
        last = messages[-1].get("content") if messages else ""
        if isinstance(last, str) and last.startswith("SUM"):
            self.summarized += 1
            return {"content": "MERGED"}
        return {"content": "ok"}

    async def run(self):
        db, ids = self.db, self.ids
        original = cagent_adapter_module._make_model
        cagent_adapter_module._make_model = lambda client, name: self.model
        try:
            agent = await db.create_agent(AgentTemplate(**AGENT))
            await db.create_session(agent.id, working_dir=".", session_id="s")
            for text, hours in (("A", 0), ("B", 10), ("C", 20)):
                ids[text] = await _add_turn(db, text, hours)
            await build_runner(await db.get_session("s"), agent, db, self.registry)
            await db.update_session_status("s", SessionStatus.WAITING_USER)

            first = await compress_session("s", CompressRequest(since=SINCE, instruction="SUM"),
                                           db=db, registry=self.registry)
            assert first["status"] == "compressed" and first["kind"] == "range"
            s1 = next(m for m in await db.get_messages("s")
                      if (m.metadata or {}).get("cagent_name") == "range_summary")
            ids["S1"] = s1.id

            s1e = await edit_message("s", s1.id, EditMessageRequest(content="MERGED (edited)"),
                                     db=db, registry=self.registry)
            assert s1e.id != s1.id
            ids["S1e"] = s1e.id

            ids["D"] = await _add_turn(db, "D", 30)
            second = await compress_session("s", CompressRequest(since=SINCE, instruction="SUM"),
                                            db=db, registry=self.registry)
            assert second["status"] == "compressed" and second["kind"] == "range"
            live = [m for m in await db.get_messages("s", include_deleted=True) if m.deleted_at is None]
            s2 = next(m for m in live if (m.metadata or {}).get("cagent_name") == "range_summary")
            assert s2.id not in (s1.id, s1e.id)
            ids["S2"] = s2.id
            for text in ("B", "C", "D"):
                ids[f"re {text}"] = _wire_id({m.id: m for m in await db.get_messages("s", include_deleted=True)}, text)
            return self
        finally:
            cagent_adapter_module._make_model = original
            for sid in list(getattr(self.registry, "_runners", {})):
                await self.registry.remove(sid)


def _scenario() -> Scenario:
    return asyncio.run(Scenario().run())


def test_setup_rows_name_the_expected_summaries():
    """Guards the fixture: this is the state the bug needs (S1 pre-edit id on B/C)."""
    s = _scenario()
    rows = {m.id: m for m in asyncio.run(s.db.get_messages("s", include_deleted=True))}
    cb = lambda key: (rows[s.ids[key]].metadata or {}).get("compressed_by")  # noqa: E731
    assert cb("B") == s.ids["S1"] and cb("C") == s.ids["S1"] and cb("re B") == s.ids["S1"]
    assert cb("S1e") == s.ids["S2"] and cb("D") == s.ids["S2"] and cb("re D") == s.ids["S2"]
    assert (rows[s.ids["S1"]].metadata or {}).get("edited_to") == s.ids["S1e"]
    assert rows[s.ids["S1"]].deleted_at is not None


def test_expanding_merged_summary_shows_rows_covered_by_pre_edit_version():
    """S2's expansion: B, re B, C, re C (under pre-edit S1), S1e, D, re D (under S2)."""
    s = _scenario()
    expanded = asyncio.run(compressed_messages(s.db, "s", s.ids["S2"]))
    assert [m.id for m in expanded] == [
        s.ids["B"], s.ids["re B"], s.ids["C"], s.ids["re C"], s.ids["S1e"], s.ids["D"], s.ids["re D"]]
    assert [m.content for m in expanded if m.role == MessageRole.USER] == [
        "B", "C", "MERGED (edited)", "D"]
    # The stale pre-edit summary row stays out: its edited copy stands for it.
    assert s.ids["S1"] not in {m.id for m in expanded}


def test_expanding_edited_summary_alone_still_shows_its_originals():
    """S1e on its own: B and C (covered by its pre-edit version), not D (S2's)."""
    s = _scenario()
    expanded = asyncio.run(compressed_messages(s.db, "s", s.ids["S1e"]))
    assert {m.id for m in expanded} == {s.ids["B"], s.ids["re B"], s.ids["C"], s.ids["re C"]}


def test_locate_row_under_pre_edit_summary_opens_only_the_merged_summary():
    """locate(B): expand == [S2] (the summary that is shown), not [S2, S1e]."""
    s = _scenario()
    for key in ("B", "C", "re C"):
        spot = asyncio.run(locate_message(s.db, "s", s.ids[key]))
        assert spot == {"message_id": s.ids[key], "role": MessageRole.AGENT if key == "re C" else MessageRole.USER,
                        "expand": [s.ids["S2"]], "deleted": False}, key


def test_locate_pre_edit_id_follows_edit_chain_under_merged_summary():
    """locate(S1): the current version S1e, made visible by expanding S2."""
    s = _scenario()
    spot = asyncio.run(locate_message(s.db, "s", s.ids["S1"]))
    assert spot == {"message_id": s.ids["S1e"], "role": MessageRole.USER,
                    "expand": [s.ids["S2"]], "deleted": False}


def test_locate_row_covered_by_merged_summary_directly():
    """D is covered by S2 itself: unchanged behaviour."""
    s = _scenario()
    spot = asyncio.run(locate_message(s.db, "s", s.ids["D"]))
    assert spot == {"message_id": s.ids["D"], "role": MessageRole.USER,
                    "expand": [s.ids["S2"]], "deleted": False}


def test_multilevel_edit_chain_then_fold():
    """Edits of edits (V1 -> V2 -> V3, each version covering its own row), then
    V3 folded into M with D: expanding M shows every version's rows plus the
    newest version only; expanding V3 alone shows B and C. Built directly on
    the mock database: the point is the chain walk, not the compression path.
    """
    db = MockMemoryDatabase()

    async def build():
        agent = await db.create_agent(AgentTemplate(**{**AGENT, "name": "chain"}))
        await db.create_session(agent.id, working_dir=".", session_id="s")

        async def add(text, hours, metadata=None):
            return await db.add_message("s", MessageRole.USER, text,
                                        created_at=T0 + timedelta(hours=hours), metadata=metadata)

        meta = {"cagent_name": "range_summary", "replaced_message_ids": [], "since": T0.isoformat()}
        # Like a real range summary, V1 is dated after what it covers (B, C),
        # and its edited copies inherit that created_at (app.core.edited).
        b = await add("B", 2)
        v1 = await add("V1", 4, dict(meta))
        await db.soft_delete_messages("s", [b.id], metadata={"compressed_by": v1.id})
        v2 = await db.replace_message("s", v1.id, "V2", {**meta, "edit_from": v1.id})
        c = await add("C", 3)
        await db.soft_delete_messages("s", [c.id], metadata={"compressed_by": v2.id})
        v3 = await db.replace_message("s", v2.id, "V3", {**meta, "edit_from": v2.id})
        merged = await add("M", 6, {**meta, "replaced_message_ids": [v3.id, "d"]})
        d = await add("D", 5)
        await db.soft_delete_messages("s", [v3.id, d.id], metadata={"compressed_by": merged.id})
        return v1, v2, v3, b, c, d, merged

    v1, v2, v3, b, c, d, merged = asyncio.run(build())

    expanded = asyncio.run(compressed_messages(db, "s", merged.id))
    assert [m.content for m in expanded] == ["B", "C", "V3", "D"]
    assert [m.id for m in expanded] == [b.id, c.id, v3.id, d.id]

    only_v3 = asyncio.run(compressed_messages(db, "s", v3.id))
    assert [m.content for m in only_v3] == ["B", "C"]

    spot = asyncio.run(locate_message(db, "s", b.id))
    assert spot["expand"] == [merged.id]
    spot = asyncio.run(locate_message(db, "s", v1.id))
    assert spot == {"message_id": v3.id, "role": MessageRole.USER,
                    "expand": [merged.id], "deleted": False}
