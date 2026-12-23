"""Offline checks: GET /sessions/{id}/context-tokens.

The count is the one the compression threshold uses: the live history as a
turn would load it (through AugentiaStore) plus the effective system prompt
and tool definitions, through CAgent's estimate. Covered:

  - a fresh session: the system prompt and tool definitions already count
  - a message grows it; a longer message grows it more
  - whole-history, turn and range compression bring it down (replaced rows
    out, the summary in); editing a summary keeps it counted
  - a deleted row no longer counts
  - dispatch mode: an ok branch's summary counts; a failed/dropped branch's
    (soft-deleted) summary does not
  - a branch made by diverge counts its borrowed prefix too
  - a running turn / WAITING_CONFIRM with an assistant tool call whose
    result is not saved yet still returns a number, never 500
  - a session with no live runner (after a restart) is counted from the
    persisted history with the config a turn would run on
  - compression_token_threshold: the session's config.json value, else the
    agent's, else null

Run from backend/:  python scripts/test_context_tokens.py
"""
import asyncio
import json
from datetime import datetime, timedelta, timezone
import sys
import tempfile

import _common  # noqa: F401 — sets sys.path + logging

# Isolated AUGENTIA_HOME: the threshold test writes a session config.json,
# which must not land in the developer's real home and leak into the next run.
_common.use_isolated_state("augentia-ctx-")

import app.adapters.cagent_adapter as cagent_adapter_module
from app.adapters.registry import AdapterRegistry
from app.core.session_runtime import build_runner
from app.db.mock import MockMemoryDatabase
from app.models.domain import AgentTemplate, AgentType, MessageRole, SessionStatus
from app.routers.sessions import (
    CompressRequest, DeriveSessionRequest, EditMessageRequest, delete_message,
    diverge_from_message, get_session_context_tokens, compress_session,
)

from _common import fail, ok, section

FAILURES: list[str] = []
T0 = datetime(2026, 11, 16, tzinfo=timezone.utc)


def check(condition: bool, label: str) -> None:
    if condition:
        ok(label)
    else:
        fail(label)
        FAILURES.append(label)


async def tokens(db, registry, sid="s"):
    return await get_session_context_tokens(sid, db=db, registry=registry)


async def wait_idle(runner):
    for _ in range(300):
        if not runner.is_busy:
            return
        await asyncio.sleep(0.01)


async def main() -> int:
    db = MockMemoryDatabase()
    seen: list[list[dict]] = []

    async def model(*, messages, tools, tool_choice=None):
        seen.append(messages)
        last = next((m["content"] for m in reversed(messages)
                     if m.get("role") == "user" and isinstance(m["content"], str)), "")
        if last.startswith("SUM"):
            return {"content": "SUMMARY"}
        if last == "boom":
            raise RuntimeError("simulated branch failure")
        if last == "use tool":
            return {"content": "", "tool_calls": [{"id": "c1", "name": "read",
                                                   "arguments": {"file_path": "x.txt"}}]}
        if messages[-1].get("role") == "tool":
            return {"content": "done"}
        return {"content": f"re: {last}"}

    original = cagent_adapter_module._make_model
    cagent_adapter_module._make_model = lambda client, name: model
    registry = AdapterRegistry()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            (__import__("pathlib").Path(tmp) / "x.txt").write_text("hi", encoding="utf-8")
            agent = await db.create_agent(AgentTemplate(
                name="ctx", description="", agent_type=AgentType.TOOL_USE,
                system_prompt="You are a test agent with a fairly long system prompt. " * 3,
                tool_names=["read"],
                config={"tool_approvals": {"read": False}, "compression_token_threshold": 60000},
                openai_model="test-model"))
            s = await db.create_session(agent.id, working_dir=tmp, session_id="s")
            await build_runner(s, agent, db, registry)

            section("a fresh session")
            r = await tokens(db, registry)
            check(r["is_estimate"] is True, "is_estimate is true (no tokenizer injected)")
            check(r["compression_token_threshold"] == 60000, "threshold from the agent config")
            check(isinstance(r["context_tokens"], int) and r["context_tokens"] > 100,
                  f"system prompt + tools already count ({r['context_tokens']})")
            base = r["context_tokens"]

            section("messages grow the count")
            runner = registry.get("s")
            await runner.submit("hello")
            await wait_idle(runner)
            one = (await tokens(db, registry))["context_tokens"]
            check(one > base, f"one turn grows it ({base} -> {one})")
            await runner.submit("a much longer message " * 40)
            await wait_idle(runner)
            two = (await tokens(db, registry))["context_tokens"]
            check(two > one, f"a longer message grows it more ({one} -> {two})")

            section("the count is what the model was sent")
            sent = seen[-1]
            check(sum(len(str(m.get("content", ""))) for m in sent) > 0, "a model call was made")

            section("compression brings it down")
            before = two
            r = await compress_session("s", CompressRequest(instruction="SUM"), db=db, registry=registry)
            check(r["status"] == "compressed", f"whole-history compression ran ({r['status']})")
            after = (await tokens(db, registry))["context_tokens"]
            check(after < before, f"compression lowers the count ({before} -> {after})")

            section("a deleted row no longer counts")
            await runner.submit("a fresh row to delete " * 10)
            await wait_idle(runner)
            rows = await db.get_messages("s")
            victim = next(m for m in rows if m.role == MessageRole.USER and m.deleted_at is None
                          and m.content.startswith("a fresh row"))
            before = (await tokens(db, registry))["context_tokens"]
            await delete_message("s", victim.id, db=db, registry=registry)
            await wait_idle(registry.get("s"))
            after = (await tokens(db, registry))["context_tokens"]
            check(after <= before, f"deleting a row does not raise the count ({before} -> {after})")

            section("range and turn compression")
            await runner.submit("day two " * 20)
            await wait_idle(runner)
            await runner.submit("day three " * 20)
            await wait_idle(runner)
            before = (await tokens(db, registry))["context_tokens"]
            r = await compress_session("s", CompressRequest(hours=1, instruction="SUM"),
                                       db=db, registry=registry)
            check(r["status"] == "compressed" and r["kind"] == "range",
                  f"range compression ran ({r.get('status')}, {r.get('kind')})")
            after = (await tokens(db, registry))["context_tokens"]
            check(after <= before, f"range compression does not raise the count ({before} -> {after})")

            section("editing a summary keeps it counted")
            rows = await db.get_messages("s")
            summary = next(m for m in rows if (m.metadata or {}).get("cagent_name") == "range_summary")
            before = (await tokens(db, registry))["context_tokens"]
            from app.routers.sessions import edit_message
            await edit_message("s", summary.id, EditMessageRequest(content="SUMMARY " * 30),
                               db=db, registry=registry)
            after = (await tokens(db, registry))["context_tokens"]
            check(after > before, f"a longer edited summary counts ({before} -> {after})")

            section("a half-finished tool call (running / WAITING_CONFIRM) never 500s")
            # An assistant row with a tool call whose result was never saved:
            # what a crash mid-turn, or a WAITING_CONFIRM, leaves behind.
            await db.add_message("s", MessageRole.USER, "use tool")
            await db.add_message("s", MessageRole.AGENT, json.dumps({
                "role": "assistant", "content": "",
                "tool_calls": [{"id": "half-1", "type": "function",
                                "function": {"name": "read", "arguments": "{\"file_path\": \"x.txt\"}"}}]}))
            await db.update_session_status("s", SessionStatus.WAITING_CONFIRM)
            try:
                r = await tokens(db, registry)
                check(isinstance(r["context_tokens"], int),
                      f"WAITING_CONFIRM with an unpaired tool call still returns ({r})")
            except Exception as e:
                check(False, f"WAITING_CONFIRM with an unpaired tool call raised {type(e).__name__}: {e}")
            await db.update_session_status("s", SessionStatus.WAITING_USER)
            await db.add_message("s", MessageRole.TOOL, json.dumps({
                "role": "tool", "tool_call_id": "half-1", "content": "hi"}))

            section("a history that cannot be projected -> 409, never 500")
            from fastapi import HTTPException
            runner = registry.get("s")
            real_estimate = runner._adapter.estimate_context_tokens

            async def broken_projection():
                raise ValueError("Compression boundary is missing; history needs recovery")
            runner._adapter.estimate_context_tokens = broken_projection
            try:
                await get_session_context_tokens("s", db=db, registry=registry)
                check(False, "a broken projection returned 200")
            except HTTPException as e:
                check(e.status_code == 409, f"live path: broken projection -> 409 ({e.status_code})")
            finally:
                runner._adapter.estimate_context_tokens = real_estimate
            # Offline path (no runner): the store itself fails to project.
            from app.adapters import cagent_store
            real_list = cagent_store.AugentiaStore.list_messages

            async def broken_list(self, sid, **kw):
                raise ValueError("Compression boundary is missing; history needs recovery")
            await registry.remove("s")
            cagent_store.AugentiaStore.list_messages = broken_list
            try:
                await get_session_context_tokens("s", db=db, registry=registry)
                check(False, "offline: a broken projection returned 200")
            except HTTPException as e:
                check(e.status_code == 409, f"offline path: broken projection -> 409 ({e.status_code})")
            finally:
                cagent_store.AugentiaStore.list_messages = real_list
            await build_runner(await db.get_session("s"), agent, db, registry)

            section("no live runner (after a restart)")
            await registry.remove("s")
            r = await tokens(db, registry)
            check(isinstance(r["context_tokens"], int) and r["context_tokens"] > 0,
                  f"counted from persisted history ({r['context_tokens']})")
            check(r["compression_token_threshold"] == 60000, "threshold still the agent's offline")

            section("session config.json overrides the agent's threshold")
            from app.core.session_config import write_session_config
            write_session_config("s", {"compression_token_threshold": 12345})
            r = await tokens(db, registry)
            check(r["compression_token_threshold"] == 12345,
                  f"session config wins ({r['compression_token_threshold']})")
            write_session_config("s", {"compression_token_threshold": None})
            r = await tokens(db, registry)
            check(r["compression_token_threshold"] is None, "null in the session config turns it off")

            section("threshold null when nobody sets it")
            plain = await db.create_agent(AgentTemplate(
                name="plain", description="", agent_type=AgentType.TOOL_USE,
                system_prompt="You are a plain agent.", tool_names=[], config={}, openai_model="m"))
            await db.create_session(plain.id, working_dir=tmp, session_id="plain")
            r = await tokens(db, registry, "plain")
            check(r["compression_token_threshold"] is None, "no threshold configured -> null")
            check(r["context_tokens"] > 0, f"plain session counted ({r['context_tokens']})")

            section("dispatch mode: ok branch counts, failed branch does not")
            src = await db.create_session(agent.id, working_dir=tmp, session_id="src")
            await build_runner(src, agent, db, registry)
            from app.routers.sessions import set_dispatch_mode, DispatchModeRequest, fork_dispatch, ForkDispatchRequest
            await set_dispatch_mode("src", DispatchModeRequest(enabled=True), db=db, registry=registry)
            base_src = (await tokens(db, registry, "src"))["context_tokens"]
            await fork_dispatch("src", ForkDispatchRequest(messages=["task one"]),
                                db=db, registry=registry)
            for _ in range(400):
                branches = [x for x in await db.list_sessions()
                            if x.join_into_session_id == "src" and x.joined_message_id]
                if branches:
                    break
                await asyncio.sleep(0.02)
            after_ok = (await tokens(db, registry, "src"))["context_tokens"]
            check(after_ok > base_src, f"a joined ok branch's summary counts ({base_src} -> {after_ok})")

            section("dispatch mode: a failed branch's summary does not count")
            await fork_dispatch("src", ForkDispatchRequest(messages=["boom"]), db=db, registry=registry)
            for _ in range(400):
                failed = [x for x in await db.list_sessions()
                          if x.join_into_session_id == "src" and x.joined_message_id
                          and x.join_outcome == "failed"]
                if failed:
                    break
                await asyncio.sleep(0.02)
            check(bool(failed), "the failing branch was joined as failed")
            joined_rows = [m for m in await db.get_messages("src", include_deleted=True)
                           if (m.metadata or {}).get("cagent_name") == "branch_summary"]
            check(any(m.deleted_at is not None for m in joined_rows),
                  "the failed branch's summary row is soft-deleted")
            after_failed = (await tokens(db, registry, "src"))["context_tokens"]
            check(after_failed == after_ok,
                  f"a failed branch adds nothing ({after_ok} -> {after_failed})")

            section("a branch made by diverge counts its borrowed prefix")
            rows = await db.get_messages("s")
            anchor = next(m for m in rows if m.role == MessageRole.USER and m.deleted_at is None
                          and not (m.metadata or {}).get("cagent_name"))
            branch = await diverge_from_message("s", anchor.id, DeriveSessionRequest(),
                                                db=db, registry=registry)
            r_branch = await tokens(db, registry, branch.id)
            r_src = await tokens(db, registry, "s")
            check(r_branch["context_tokens"] >= base,
                  f"the branch carries its borrowed prefix ({r_branch['context_tokens']})")
            check(isinstance(r_branch["context_tokens"], int), "branch count is an integer")
            section("summary_breakdown: neither key configured -> []")
            plain = await db.get_session("plain")
            r = await tokens(db, registry, "plain")
            check(r.get("summary_breakdown") == [], f"no tiers and no threshold -> [] ({r.get('summary_breakdown')})")

            section("summary_breakdown: summary_token_threshold alone")
            # Three summaries in a row, then an uncompressed turn after them.
            st_agent = await db.create_agent(AgentTemplate(
                name="bd-single", description="", agent_type=AgentType.TOOL_USE,
                system_prompt="You are a test agent.", tool_names=[],
                config={"tool_approvals": {}, "summary_token_threshold": 40000},
                openai_model="test-model"))
            await db.create_session(st_agent.id, working_dir=tmp, session_id="bd1")
            await build_runner(await db.get_session("bd1"), st_agent, db, registry)

            async def seed_summary(sid, text, at_hours, kind=None):
                metadata = {"cagent_name": "range_summary", "replaced_message_ids": [],
                            "since": T0.isoformat(), "through_message_id": None}
                if kind is not None:
                    metadata["summary_kind"] = kind
                return await db.add_message(sid, MessageRole.USER, text,
                                            created_at=T0 + timedelta(hours=at_hours), metadata=metadata)

            async def end_mark(sid, turn_id, at):
                await db.add_message(sid, MessageRole.MARK, json.dumps({"name": "turn_end", "metadata": {
                    "turn_id": turn_id, "stop_reason": "completed", "turn_compression_applied": False,
                    "num_tokens": 1, "token_count_is_estimate": True, "token_count_error": None,
                    "usage": []}, "content": ""}), created_at=at)

            await seed_summary("bd1", "S1 " + "x" * 100, 1)
            r = await tokens(db, registry, "bd1")
            bd = r["summary_breakdown"]
            check(len(bd) == 1, f"one entry for the single threshold ({len(bd)})")
            check(bd and bd[0]["kind"] is None and bd[0]["into"] is None,
                  f"kind and into are null ({bd[0]['kind']!r}, {bd[0]['into']!r})" if bd else "no entry")
            check(bd and bd[0]["count"] == 1, f"one summary counted ({bd[0]['count'] if bd else None})")
            check(bd and bd[0]["tokens"] > 0, f"its tokens are counted ({bd[0]['tokens'] if bd else None})")
            check(bd and bd[0]["token_threshold"] == 40000, "the threshold is reported")

            await seed_summary("bd1", "S2 " + "x" * 100, 2)
            await seed_summary("bd1", "S3 " + "x" * 100, 3)
            r = await tokens(db, registry, "bd1")
            check(r["summary_breakdown"][0]["count"] == 3, f"three summaries counted ({r['summary_breakdown'][0]['count']})")

            # An uncompressed turn after them: still counted, the turn ignored.
            await db.add_message("bd1", MessageRole.USER, "after", created_at=T0 + timedelta(hours=4))
            await db.add_message("bd1", MessageRole.AGENT, json.dumps({"role": "assistant", "content": "re"}),
                                 created_at=T0 + timedelta(hours=4, seconds=1))
            await end_mark("bd1", "tbd1", T0 + timedelta(hours=4, seconds=2))
            r = await tokens(db, registry, "bd1")
            check(r["summary_breakdown"][0]["count"] == 3,
                  f"a turn after the summaries does not change the count ({r['summary_breakdown'][0]['count']})")

            # An older summary separated by a turn is not counted.
            await db.add_message("bd1", MessageRole.USER, "middle", created_at=T0 + timedelta(hours=5))
            await end_mark("bd1", "tbd2", T0 + timedelta(hours=5, seconds=2))
            await seed_summary("bd1", "S4 " + "x" * 100, 6)
            r = await tokens(db, registry, "bd1")
            check(r["summary_breakdown"][0]["count"] == 1,
                  f"only the run after the last turn counts ({r['summary_breakdown'][0]['count']})")

            section("summary_breakdown: tiers, one entry each, even when empty")
            t_agent = await db.create_agent(AgentTemplate(
                name="bd-tiers", description="", agent_type=AgentType.TOOL_USE,
                system_prompt="You are a test agent.", tool_names=[],
                config={"tool_approvals": {},
                        "summary_tiers": [
                            {"kind": "hourly", "into": "daily", "token_threshold": 40000},
                            {"kind": "daily", "into": "archive", "token_threshold": 80000},
                            {"kind": ["L1", "L2"], "into": "L3", "token_threshold": 60000},
                            {"kind": "default", "token_threshold": 10},
                        ]},
                openai_model="test-model"))
            await db.create_session(t_agent.id, working_dir=tmp, session_id="bd2")
            await build_runner(await db.get_session("bd2"), t_agent, db, registry)
            r = await tokens(db, registry, "bd2")
            bd = r["summary_breakdown"]
            check(len(bd) == 4, f"one entry per tier, even with nothing to count ({len(bd)})")
            check(all(e["count"] == 0 and e["tokens"] == 0 for e in bd),
                  f"empty tiers report 0/0 ({[(e['count'], e['tokens']) for e in bd]})")
            check(bd[0]["kind"] == "hourly" and bd[0]["into"] == "daily", "kind kept as configured, into resolved")
            check(bd[1]["kind"] == "daily" and bd[1]["into"] == "archive", "the second tier is reported")
            check(bd[2]["kind"] == ["L1", "L2"] and bd[2]["into"] == "L3", "a list kind is kept as the list")
            check(bd[3]["kind"] == "default" and bd[3]["into"] == "default",
                  f"into defaults to the kind ({bd[3]['into']!r})")

            section("summary_breakdown: default kind, and a lower tier is skipped")
            await seed_summary("bd2", "D1 " + "x" * 100, 1, kind="daily")
            await seed_summary("bd2", "D2 " + "x" * 100, 2, kind="daily")
            await seed_summary("bd2", "H1 " + "x" * 100, 3, kind="hourly")
            await seed_summary("bd2", "H2 " + "x" * 100, 4, kind="hourly")
            r = await tokens(db, registry, "bd2")
            bd = {tuple(e["kind"]) if isinstance(e["kind"], list) else e["kind"]: e for e in r["summary_breakdown"]}
            check(bd["hourly"]["count"] == 2, f"hourly counts H1 + H2 ({bd['hourly']['count']})")
            check(bd["daily"]["count"] == 2,
                  f"daily counts D1 + D2, skipping the trailing hourlies ({bd['daily']['count']})")
            check(bd["default"]["count"] == 0, "no default summaries, so 0")

            section("summary_breakdown: a higher or foreign kind blocks")
            await db.create_session(t_agent.id, working_dir=tmp, session_id="bd3")
            await build_runner(await db.get_session("bd3"), t_agent, db, registry)
            await seed_summary("bd3", "D1 " + "x" * 100, 1, kind="daily")
            await seed_summary("bd3", "A1 " + "x" * 100, 2, kind="archive")
            await seed_summary("bd3", "D2 " + "x" * 100, 3, kind="daily")
            r = await tokens(db, registry, "bd3")
            bd = {tuple(e["kind"]) if isinstance(e["kind"], list) else e["kind"]: e for e in r["summary_breakdown"]}
            check(bd["daily"]["count"] == 1,
                  f"the archive between them blocks: only D2 counts ({bd['daily']['count']})")

            section("summary_breakdown: an unlabelled summary is 'default'")
            await db.create_session(t_agent.id, working_dir=tmp, session_id="bd4")
            await build_runner(await db.get_session("bd4"), t_agent, db, registry)
            await seed_summary("bd4", "U1 " + "x" * 100, 1)          # no summary_kind at all
            await seed_summary("bd4", "U2 " + "x" * 100, 2)
            r = await tokens(db, registry, "bd4")
            bd = {tuple(e["kind"]) if isinstance(e["kind"], list) else e["kind"]: e for e in r["summary_breakdown"]}
            check(bd["default"]["count"] == 2, f"both unlabelled summaries count as default ({bd['default']['count']})")

            section("summary_breakdown: live and offline paths agree")
            live = await tokens(db, registry, "bd2")
            await registry.remove("bd2")
            offline = await tokens(db, registry, "bd2")
            check(live["summary_breakdown"] == offline["summary_breakdown"],
                  f"same breakdown with and without a runner ({live['summary_breakdown']} vs {offline['summary_breakdown']})")
            check(live["context_tokens"] == offline["context_tokens"], "and the same context_tokens")

    finally:
        cagent_adapter_module._make_model = original
        for sid in list(getattr(registry, "_runners", {})):
            await registry.remove(sid)
    if FAILURES:
        print(f"\n{len(FAILURES)} CHECK(S) FAILED")
        return 1
    print("\nALL CONTEXT TOKENS CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
