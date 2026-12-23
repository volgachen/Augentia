"""Offline checks: compress only what is after the last range_summary.

Two ways to get there, both producing one new range_summary and leaving
earlier summaries in place:

  - manual: POST /compress {"after_last_summary": true}
  - automatic: the token / turn threshold, at the end of a turn (run_turn)
    and, for a dispatching host, after a branch result joined

Covers:
  1. manual after_last_summary with no summary yet -> all completed turns
     become the first range_summary; again after new turns -> only those
     turns become S2 and S1 stays live; again with nothing new -> skipped
  2. manual without after_last_summary -> the whole-history
     compression_completed mark, covering S1 and S2
  3. after_last_summary with since / hours / span -> 422
  4. a session with compression_token_threshold (or turn threshold):
     the end-of-turn compression is a range_summary and the old one stays
  5. a dispatching host with a threshold: after a branch joins, the host
     compresses the turns after its last summary on its own
  6. a branch made by diverge: after_last_summary skips the borrowed prefix

Run from backend/:  python scripts/test_compress_after_summary.py
"""
import asyncio
import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone

import _common  # noqa: F401 — sets sys.path + logging
_common.use_isolated_state("augentia-after-summary-")

import app.adapters.cagent_adapter as cagent_adapter_module
from app.adapters.registry import AdapterRegistry
from app.core.session_runtime import build_runner
from app.db.mock import MockMemoryDatabase
from app.models.domain import AgentTemplate, AgentType, MessageRole, SessionStatus
from app.routers.sessions import (
    CompressRequest, DeriveSessionRequest, compress_session, diverge_from_message,
    post_message, set_dispatch_mode, DispatchModeRequest,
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


def summaries(db, sid="s"):
    async def go():
        rows = await db.get_messages(sid, include_deleted=True)
        return ([m for m in rows if (m.metadata or {}).get("cagent_name") == "range_summary"],
                [m for m in rows if m.role == MessageRole.MARK
                 and '"compression_completed"' in (m.content or "")])
    return asyncio.run(go())


async def live_summaries(db, sid="s"):
    rows = await db.get_messages(sid)
    return [m for m in rows if (m.metadata or {}).get("cagent_name") == "range_summary"]


async def whole_summaries(db, sid="s"):
    rows = await db.get_messages(sid)
    return [m for m in rows if m.role == MessageRole.MARK and '"compression_completed"' in (m.content or "")]


async def wait_idle(runner):
    for _ in range(300):
        if not runner.is_busy:
            return
        await asyncio.sleep(0.01)


async def wait_for(pred, timeout=10.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        v = await pred() if asyncio.iscoroutinefunction(pred) else pred()
        if v:
            return v
        await asyncio.sleep(0.02)
    return None


async def main() -> int:
    db = MockMemoryDatabase()
    seen: list[list[dict]] = []

    async def model(*, messages, tools, tool_choice=None):
        seen.append(messages)
        last = next((m["content"] for m in reversed(messages)
                     if m.get("role") == "user" and isinstance(m["content"], str)), "")
        if last.startswith("SUM") or last.startswith("Summarize"):
            # Distinct per call so each summary is identifiable.
            return {"content": f"SUMMARY #{len(seen)}"}
        return {"content": f"re: {last}"}

    original = cagent_adapter_module._make_model
    cagent_adapter_module._make_model = lambda client, name: model
    registry = AdapterRegistry()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            agent = await db.create_agent(AgentTemplate(
                name="inc", description="", agent_type=AgentType.TOOL_USE,
                system_prompt="You are a test agent.", tool_names=[],
                config={"tool_approvals": {}}, openai_model="test-model"))
            s = await db.create_session(agent.id, working_dir=tmp, session_id="s")
            await build_runner(s, agent, db, registry)
            runner = registry.get("s")

            async def turn(text):
                await runner.submit(text)
                await wait_idle(runner)

            async def compress(**body):
                return await compress_session("s", CompressRequest(**body), db=db, registry=registry)

            section("1a. manual after_last_summary with no summary yet")
            await turn("one")
            await turn("two")
            r = await compress(after_last_summary=True)
            check(r["status"] == "compressed" and r["kind"] == "range",
                  f"first incremental compression ran ({r.get('status')}, {r.get('kind')})")
            live = await live_summaries(db)
            check(len(live) == 1, f"one range_summary now ({len(live)})")
            s1 = live[0].id
            whole = await whole_summaries(db)
            check(not whole, "no whole-history compression_completed was written")

            section("1b. new turns, again -> only they become S2; S1 stays")
            await turn("three")
            await turn("four")
            r = await compress(after_last_summary=True)
            check(r["status"] == "compressed" and r["kind"] == "range",
                  f"second incremental compression ran ({r})")
            live = await live_summaries(db)
            check(len(live) == 2 and s1 in {m.id for m in live},
                  f"S1 is still live and S2 was added ({[m.id[:8] for m in live]})")
            s1_row, s2_row = sorted(live, key=lambda m: m.created_at)
            check(s1_row.deleted_at is None, "S1 is not soft-deleted")
            replaced = set(s2_row.metadata.get("replaced_message_ids") or [])
            check(s1_row.id not in replaced, "S2 did not replace S1")
            section("1c. nothing new after the last summary -> skipped")
            r = await compress(after_last_summary=True)
            check(r["status"] == "skipped"
                  and r["reason"] == "no completed turns after the last summary",
                  f"skipped with the reason ({r})")
            live = await live_summaries(db)
            check(len(live) == 2, "no new summary was written")

            section("1d. the model sees S1 before S2")
            await turn("five")
            last = [m["content"] for m in seen[-1] if m.get("role") == "user"]
            summaries_seen = [c for c in last if str(c).startswith("SUMMARY")]
            check(len(summaries_seen) == 2, f"the model sees both summaries ({last[:4]})")
            check(summaries_seen == [s1_row.content, s2_row.content],
                  f"S1 comes before S2, in order ({summaries_seen})")
            # The extra turn is compressed away before the whole-history check.
            await compress(after_last_summary=True)

            section("2. manual without after_last_summary -> whole-history mark")
            r = await compress()
            check(r["status"] == "compressed" and r["kind"] == "session",
                  f"whole-history compression ran ({r.get('status')}, {r.get('kind')})")
            whole = await whole_summaries(db)
            check(len(whole) == 1, f"one compression_completed mark ({len(whole)})")
            live = await live_summaries(db)
            check(s1_row.id not in {m.id for m in live},
                  f"S1 is now under the whole-history summary (live: {[m.id[:8] for m in live]})")
            covered = set((whole[0].metadata or {}).get("replaced_message_ids") or []) if whole else set()
            check(s1_row.id in covered or s1_row.deleted_at is not None
                  or (await db.get_message(s1_row.id)).deleted_at is not None,
                  "S1 was replaced by the whole-history summary")

            section("3. after_last_summary excludes since / hours / span -> 422")
            from fastapi import HTTPException
            for body in ({"after_last_summary": True, "hours": 1},
                         {"after_last_summary": True, "since": T0},
                         {"after_last_summary": True, "from_message_id": "a", "through_message_id": "b"}):
                try:
                    await compress(**body)
                    check(False, f"{body} was accepted")
                except HTTPException as e:
                    check(e.status_code == 422, f"{list(body)[1:]} -> 422 ({e.status_code})")

            section("4. threshold at the end of a turn -> range_summary, old one kept")
            await registry.remove("s")
            th_agent = await db.create_agent(AgentTemplate(
                name="th", description="", agent_type=AgentType.TOOL_USE,
                system_prompt="You are a test agent.", tool_names=[],
                config={"tool_approvals": {}, "compression_turn_threshold": 2},
                openai_model="test-model"))
            t = await db.create_session(th_agent.id, working_dir=tmp, session_id="t")
            await build_runner(t, th_agent, db, registry)
            tr = registry.get("t")
            await tr.submit("a one")
            await wait_idle(tr)
            await tr.submit("a two")
            await wait_idle(tr)
            live = await live_summaries(db, "t")
            check(len(live) == 1, f"two turns reached the turn threshold -> one range_summary ({len(live)})")
            first_id = live[0].id if live else None
            await tr.submit("a three")
            await wait_idle(tr)
            live = await live_summaries(db, "t")
            check(len(live) == 1, f"one turn after it is below the threshold -> nothing new ({len(live)})")
            await tr.submit("a four")
            await wait_idle(tr)
            live = await live_summaries(db, "t")
            check(len(live) == 2 and first_id in {m.id for m in live},
                  f"two more turns -> a second range_summary, the first kept ({len(live)})")
            whole = await whole_summaries(db, "t")
            check(not whole, "the threshold path never wrote a whole-history mark")

            section("5. dispatch host: after a branch joins, the host compresses on its own")
            d_agent = await db.create_agent(AgentTemplate(
                name="disp", description="", agent_type=AgentType.TOOL_USE,
                system_prompt="You are a dispatch host.", tool_names=[],
                config={"tool_approvals": {}, "compression_turn_threshold": 2},
                openai_model="test-model"))
            await db.create_session(d_agent.id, working_dir=tmp, session_id="host")
            await build_runner(await db.get_session("host"), d_agent, db, registry)
            # A normal turn first, so branches have history to borrow.
            hr = registry.get("host")
            await hr.submit("host setup")
            await wait_idle(hr)
            await set_dispatch_mode("host", DispatchModeRequest(enabled=True), db=db, registry=registry)
            from app.routers.sessions import PostMessageRequest
            for text in ("task one", "task two"):
                await post_message("host", PostMessageRequest(content=text), db=db, registry=registry)
            async def _two_joined():
                return await _joined_count(db, "host") >= 2
            joined = await wait_for(_two_joined, timeout=15)
            branches = [b for b in await db.list_sessions() if b.join_into_session_id == "host"]
            check(joined is not None,
                  f"two branch results joined the host (branches={[(b.id[:8], bool(b.joined_message_id), b.join_outcome) for b in branches]})")
            async def _one_summary():
                return len(await live_summaries(db, "host")) >= 1
            await wait_for(_one_summary, timeout=10)
            live = await live_summaries(db, "host")
            check(len(live) >= 1, f"the host compressed the joined turns into a range_summary ({len(live)})")
            covered = set()
            for m in live:
                covered |= set((m.metadata or {}).get("replaced_message_ids") or [])
            joined_rows = [m.id for m in await db.get_messages("host", include_deleted=True)
                           if (m.metadata or {}).get("cagent_name") == "branch_summary"]
            check(any(j in covered for j in joined_rows),
                  "the host's range_summary replaced a joined branch_summary")
            whole = await whole_summaries(db, "host")
            check(not whole, "the host's automatic compression is not a whole-history mark")

            section("6. a diverged branch skips the borrowed prefix")
            await registry.remove("s")
            await build_runner(await db.get_session("s"), agent, db, registry)
            await registry.get("s").submit("a live row to diverge from")
            await wait_idle(registry.get("s"))
            rows = await db.get_messages("s", include_deleted=True)
            anchor = next(m for m in rows if m.role == MessageRole.USER and m.deleted_at is None
                          and not (m.metadata or {}).get("cagent_name"))
            branch = await diverge_from_message("s", anchor.id, DeriveSessionRequest(),
                                                db=db, registry=registry)
            br = registry.get(branch.id)
            await br.submit("branch own turn")
            await wait_idle(br)
            r = await compress_session(branch.id, CompressRequest(after_last_summary=True),
                                       db=db, registry=registry)
            check(r["status"] == "compressed" and r["kind"] == "range",
                  f"the branch compressed its own turn ({r})")
            bl = [m for m in await live_summaries(db, branch.id)
                  if not (m.metadata or {}).get("borrowed_from")]
            check(len(bl) == 1, f"one range_summary of the branch's own ({len(bl)})")
            covered = set(bl[0].metadata.get("replaced_message_ids") or []) if bl else set()
            borrowed_rows = [m for m in await db.get_messages(branch.id, include_deleted=True)
                             if (m.metadata or {}).get("borrowed_from")]
            check(not covered & {m.id for m in borrowed_rows},
                  "the branch's summary replaced no borrowed row")

            # ---- summary_kind labels, per-kind selection, L2 merging ----

            section("A. summary_kind is recorded and survives an edit")
            k_agent = await db.create_agent(AgentTemplate(
                name="kind", description="", agent_type=AgentType.TOOL_USE,
                system_prompt="You are a test agent.", tool_names=[],
                config={"tool_approvals": {}}, openai_model="test-model"))
            await db.create_session(k_agent.id, working_dir=tmp, session_id="k")
            await build_runner(await db.get_session("k"), k_agent, db, registry)
            kr = registry.get("k")
            await kr.submit("k one")
            await wait_idle(kr)
            r = await compress_session("k", CompressRequest(after_last_summary=True, summary_kind="hourly"),
                                       db=db, registry=registry)
            check(r["status"] == "compressed", f"hourly summary written ({r})")
            rows = await db.get_messages("k", include_deleted=True)
            hourly = next(m for m in rows if (m.metadata or {}).get("cagent_name") == "range_summary")
            check((hourly.metadata or {}).get("summary_kind") == "hourly",
                  f"metadata.summary_kind == 'hourly' ({(hourly.metadata or {}).get('summary_kind')!r})")
            from app.routers.sessions import edit_message, EditMessageRequest
            edited = await edit_message("k", hourly.id, EditMessageRequest(content="hourly edited"),
                                        db=db, registry=registry)
            check((edited.metadata or {}).get("summary_kind") == "hourly",
                  "an edited summary keeps its summary_kind")
            from fastapi import HTTPException
            try:
                await compress_session("k", CompressRequest(after_last_summary=True, summary_kind="   "),
                                       db=db, registry=registry)
                check(False, "blank summary_kind was accepted")
            except HTTPException as e:
                check(e.status_code == 422, f"blank summary_kind -> 422 ({e.status_code})")
            try:
                await compress_session("k", CompressRequest(after_last_summary="   "), db=db, registry=registry)
                check(False, "blank after_last_summary was accepted")
            except HTTPException as e:
                check(e.status_code == 422, f"blank after_last_summary -> 422 ({e.status_code})")

            section("B. after_last_summary='daily' folds the hourly summaries after the last daily")
            b_agent = await db.create_agent(AgentTemplate(
                name="tiers-b", description="", agent_type=AgentType.TOOL_USE,
                system_prompt="You are a test agent.", tool_names=[],
                config={"tool_approvals": {}}, openai_model="test-model"))
            await db.create_session(b_agent.id, working_dir=tmp, session_id="b")
            await build_runner(await db.get_session("b"), b_agent, db, registry)

            async def end_mark(sid, turn_id, at):
                await db.add_message(sid, MessageRole.MARK, json.dumps({"name": "turn_end", "metadata": {
                    "turn_id": turn_id, "stop_reason": "completed", "turn_compression_applied": False,
                    "num_tokens": 1, "token_count_is_estimate": True, "token_count_error": None,
                    "usage": []}, "content": ""}), created_at=at)

            async def seed_summary(sid, content, kind, at_hours):
                return await db.add_message(
                    sid, MessageRole.USER, content, created_at=T0 + timedelta(hours=at_hours),
                    metadata={"cagent_name": "range_summary", "replaced_message_ids": [],
                              "since": T0.isoformat(), "through_message_id": None, "summary_kind": kind})

            await db.add_message("b", MessageRole.USER, "b user", created_at=T0 + timedelta(hours=1))
            await end_mark("b", "tb1", T0 + timedelta(hours=1, seconds=2))
            d1 = await seed_summary("b", "D1 daily summary", "daily", 3)
            h1 = await seed_summary("b", "H1 hourly summary", "hourly", 5)
            h2 = await seed_summary("b", "H2 hourly summary", "hourly", 7)
            t1 = await db.add_message("b", MessageRole.USER, "T1 user", created_at=T0 + timedelta(hours=9))
            await db.add_message("b", MessageRole.AGENT, json.dumps({"role": "assistant", "content": "T1 reply"}),
                                 created_at=T0 + timedelta(hours=9, seconds=1))
            await end_mark("b", "tb9", T0 + timedelta(hours=9, seconds=2))
            r = await compress_session("b", CompressRequest(after_last_summary="daily", summary_kind="daily"),
                                       db=db, registry=registry)
            check(r["status"] == "compressed" and r["kind"] == "range", f"daily fold ran ({r})")
            live = [m for m in await db.get_messages("b") if (m.metadata or {}).get("cagent_name") == "range_summary"]
            kinds = sorted((m.metadata or {}).get("summary_kind") for m in live)
            check(kinds == ["daily", "daily"], f"D1 kept and one new daily ({kinds})")
            d2 = next(m for m in live if m.id != d1.id)
            check((await db.get_message(d1.id)).deleted_at is None, "D1 is still live")
            replaced = set(d2.metadata.get("replaced_message_ids") or [])
            check({h1.id, h2.id, t1.id} <= replaced,
                  f"D2 covers H1, H2 and T1 ({sorted(i[:8] for i in replaced)})")
            check(d1.id not in replaced, "D1 was not folded")
            await registry.get("b").submit("b next")
            await wait_idle(registry.get("b"))
            model_view = [m["content"] for m in seen[-1] if m.get("role") == "user"]
            summaries_in_view = [c for c in model_view if c.startswith(("D1", "D2", "H", "SUMMARY"))]
            check(summaries_in_view[:2] == ["D1 daily summary", d2.content],
                  f"the model sees [D1, D2] ({summaries_in_view})")

            section("C. single summary_token_threshold merges two summaries automatically")
            # Hourly summaries written one after another (each after_last_summary
            # call covers the turns since the previous one), so they sit in a
            # row; once their tokens reach summary_token_threshold they merge.
            c_agent = await db.create_agent(AgentTemplate(
                name="sum-th", description="", agent_type=AgentType.TOOL_USE,
                system_prompt="You are a test agent.", tool_names=[],
                config={"tool_approvals": {}, "summary_token_threshold": 40},
                openai_model="test-model"))
            async def summarizer_c(*, messages, tools, tool_choice=None):
                # ~35 tokens each: two reach the 40 threshold, one does not.
                last = next((m["content"] for m in reversed(messages)
                             if m.get("role") == "user" and isinstance(m["content"], str)), "")
                if last.startswith("Summarize"):
                    return {"content": "x" * 45}
                return {"content": f"re: {last}"}

            saved_model_c = cagent_adapter_module._make_model
            cagent_adapter_module._make_model = lambda client, name: summarizer_c
            await db.create_session(c_agent.id, working_dir=tmp, session_id="c")
            await build_runner(await db.get_session("c"), c_agent, db, registry)
            cr = registry.get("c")

            async def hourly_summary():
                await cr.submit("c turn " + "y" * 120)
                await wait_idle(cr)
                r = await compress_session("c", CompressRequest(after_last_summary=True,
                                                               summary_kind="hourly"),
                                           db=db, registry=registry)
                return r
            r1 = await hourly_summary()
            check(r1["status"] == "compressed", f"first hourly written ({r1['status']})")
            r2 = await hourly_summary()
            check(r2["status"] == "compressed", f"second hourly written ({r2['status']})")
            live = [m for m in await db.get_messages("c") if (m.metadata or {}).get("cagent_name") == "range_summary"]
            check(len(live) == 1, f"two hourlies over the threshold merged into one ({len(live)})")
            folded = [m for m in await db.get_messages("c", include_deleted=True)
                      if (m.metadata or {}).get("cagent_name") == "range_summary"
                      and (m.metadata or {}).get("compressed_by")]
            check(len(folded) == 2, f"both hourlies were folded under it ({len(folded)})")
            check(all((m.metadata or {}).get("summary_kind") == "hourly" for m in folded),
                  "the merged rows keep their kind")
            merged = live[0]
            check((merged.metadata or {}).get("summary_kind") == "hourly",
                  "a merge of same-kind summaries keeps that kind")
            # Below the threshold: a third hourly stays separate.
            r3 = await hourly_summary()
            live = [m for m in await db.get_messages("c") if (m.metadata or {}).get("cagent_name") == "range_summary"]
            # The merged summary plus the new one is again over the threshold,
            # so they fold once more: always one live summary at this size.
            check(r3["status"] == "compressed" and len(live) == 1,
                  f"the third hourly folds into the merged one ({len(live)})")
            cagent_adapter_module._make_model = saved_model_c

            section("D. summary_tiers cascade hourly -> daily -> archive")
            # Hourly summaries written one after another (manual calls with
            # summary_kind=hourly). Two of them reach the hourly tier's
            # threshold and merge into a daily; two dailies reach the daily
            # tier's threshold and merge into an archive, in the same pass.
            d_agent = await db.create_agent(AgentTemplate(
                name="tiers", description="", agent_type=AgentType.TOOL_USE,
                system_prompt="You are a test agent.", tool_names=[],
                config={"tool_approvals": {},
                        "summary_tiers": [
                            {"kind": "hourly", "into": "daily", "token_threshold": 60},
                            {"kind": "daily", "into": "archive", "token_threshold": 60},
                        ]},
                openai_model="test-model"))

            async def summarizer_tiered(*, messages, tools, tool_choice=None):
                # ~35 tokens a summary: two hourly (70) cross 60, two daily
                # (70) do not cross 120 until a third one joins.
                last = next((m["content"] for m in reversed(messages)
                             if m.get("role") == "user" and isinstance(m["content"], str)), "")
                if last.startswith("Summarize"):
                    return {"content": "x" * 45}
                return {"content": f"re: {last}"}

            saved_model = cagent_adapter_module._make_model
            cagent_adapter_module._make_model = lambda client, name: summarizer_tiered
            try:
                await db.create_session(d_agent.id, working_dir=tmp, session_id="d")
                await build_runner(await db.get_session("d"), d_agent, db, registry)
                dr = registry.get("d")

                async def hourly():
                    await dr.submit("d turn " + "y" * 120)
                    await wait_idle(dr)
                    return await compress_session("d", CompressRequest(after_last_summary=True,
                                                                      summary_kind="hourly"),
                                                  db=db, registry=registry)

                async def kinds_live():
                    rows = await db.get_messages("d")
                    return sorted(((m.metadata or {}).get("summary_kind") or ""
                                   for m in rows if (m.metadata or {}).get("cagent_name") == "range_summary"))

                await hourly()
                await hourly()
                live_kinds = await kinds_live()
                check(live_kinds == ["daily"], f"two hourlies merged into one daily ({live_kinds})")
                await hourly()
                live_kinds = await kinds_live()
                check(live_kinds == ["daily", "hourly"],
                      f"one hourly after the daily stays ({live_kinds})")
                await hourly()
                live_kinds = await kinds_live()
                # The second daily was produced and immediately merged with the
                # first (both over the daily threshold): one archive remains.
                # Two dailies (70 tokens) cross 60: they cascade into an archive
                # in the same pass that produced the second daily.
                check(live_kinds == ["archive"], f"two dailies cascaded into an archive ({live_kinds})")
            finally:
                cagent_adapter_module._make_model = saved_model

            section("E. config validation for the two new keys")
            from app.core.session_config_validation import check_session_config, SessionConfigError

            def valid(cfg):
                try:
                    check_session_config(cfg)
                    return True
                except SessionConfigError:
                    return False

            check(valid({"summary_token_threshold": 10}), "summary_token_threshold: positive int ok")
            check(valid({"summary_token_threshold": None}), "summary_token_threshold: null ok")
            check(not valid({"summary_token_threshold": 0}), "summary_token_threshold: 0 rejected")
            check(not valid({"summary_token_threshold": "10"}), "summary_token_threshold: string rejected")
            check(valid({"summary_tiers": [{"kind": "hourly", "into": "daily", "token_threshold": 10}]}),
                  "summary_tiers: full tier ok")
            check(valid({"summary_tiers": [{"kind": "hourly", "token_threshold": 10}]}),
                  "summary_tiers: into defaults to kind")
            check(not valid({"summary_tiers": [{"kind": "", "token_threshold": 10}]}),
                  "summary_tiers: blank kind rejected")
            check(not valid({"summary_tiers": [{"kind": "h", "token_threshold": 0}]}),
                  "summary_tiers: zero threshold rejected")
            check(not valid({"summary_tiers": [{"kind": "h", "token_threshold": 10, "into": ""}]}),
                  "summary_tiers: blank into rejected")
            check(not valid({"summary_tiers": [{"kind": "h", "token_threshold": 10, "instruction": 5}]}),
                  "summary_tiers: non-string instruction rejected")
            check(not valid({"summary_tiers": [{"kind": "h", "token_threshold": 10, "bogus": 1}]}),
                  "summary_tiers: unknown key rejected")
            check(not valid({"summary_tiers": "hourly"}), "summary_tiers: non-list rejected")
            check(valid({"summary_tiers": None}), "summary_tiers: null ok")
            check(valid({"summary_tiers": [{"kind": ["L1", "L2"], "token_threshold": 10}]}),
                  "summary_tiers: kind as a list ok")
            check(not valid({"summary_tiers": [{"kind": [], "token_threshold": 10}]}),
                  "summary_tiers: empty kind list rejected")
            check(not valid({"summary_tiers": [{"kind": ["L1", ""], "token_threshold": 10}]}),
                  "summary_tiers: blank item in kind list rejected")
            check(not valid({"summary_tiers": [{"kind": [123], "token_threshold": 10}]}),
                  "summary_tiers: non-string item in kind list rejected")

            section("F. an unlabelled summary is the 'default' kind")
            # Manual, no summary_kind.
            f_agent = await db.create_agent(AgentTemplate(
                name="dflt", description="", agent_type=AgentType.TOOL_USE,
                system_prompt="You are a test agent.", tool_names=[],
                config={"tool_approvals": {}},
                openai_model="test-model"))
            await db.create_session(f_agent.id, working_dir=tmp, session_id="f")
            await build_runner(await db.get_session("f"), f_agent, db, registry)
            fr = registry.get("f")
            await fr.submit("f one")
            await wait_idle(fr)

            async def kinds_in(sid):
                rows = await db.get_messages(sid)
                return [((m.metadata or {}).get("summary_kind"), (m.metadata or {}).get("cagent_name"))
                        for m in rows if (m.metadata or {}).get("cagent_name") == "range_summary"]

            manual = await compress_session("f", CompressRequest(after_last_summary=True), db=db, registry=registry)
            check(manual["status"] == "compressed", f"unlabelled manual compression ran ({manual['status']})")
            check((await kinds_in("f"))[-1][0] == "default", f"manual summary_kind defaults to 'default' ({await kinds_in('f')})")
            # Automatic L1 at the turn threshold: a fresh session with one.
            a_agent = await db.create_agent(AgentTemplate(
                name="dflt-auto", description="", agent_type=AgentType.TOOL_USE,
                system_prompt="You are a test agent.", tool_names=[],
                config={"tool_approvals": {}, "compression_turn_threshold": 1},
                openai_model="test-model"))
            await db.create_session(a_agent.id, working_dir=tmp, session_id="fa")
            await build_runner(await db.get_session("fa"), a_agent, db, registry)
            fa = registry.get("fa")
            await fa.submit("fa one")
            await wait_idle(fa)
            live = [m for m in await db.get_messages("fa") if (m.metadata or {}).get("cagent_name") == "range_summary"]
            check(len(live) == 1 and live[0].metadata.get("summary_kind") == "default",
                  f"automatic L1 summary is 'default' too ({[m.metadata.get('summary_kind') for m in live]})")
            # A tier whose kind is "default" upgrades them.
            g_agent = await db.create_agent(AgentTemplate(
                name="dflt-up", description="", agent_type=AgentType.TOOL_USE,
                system_prompt="You are a test agent.", tool_names=[],
                config={"tool_approvals": {},
                        "summary_tiers": [{"kind": "default", "into": "L1", "token_threshold": 60}]},
                openai_model="test-model"))
            async def summarizer_g(*, messages, tools, tool_choice=None):
                last = next((m["content"] for m in reversed(messages)
                             if m.get("role") == "user" and isinstance(m["content"], str)), "")
                if last.startswith("Summarize"):
                    return {"content": "x" * 45}
                return {"content": f"re: {last}"}

            saved_model_g = cagent_adapter_module._make_model
            cagent_adapter_module._make_model = lambda client, name: summarizer_g
            await db.create_session(g_agent.id, working_dir=tmp, session_id="g")
            await build_runner(await db.get_session("g"), g_agent, db, registry)
            gr = registry.get("g")
            for i in range(2):
                await gr.submit(f"g turn {i} " + "y" * 120)
                await wait_idle(gr)
                r = await compress_session("g", CompressRequest(after_last_summary=True), db=db, registry=registry)
                check(r["status"] == "compressed", f"unlabelled summary {i} written ({r['status']})")
            live = [m for m in await db.get_messages("g") if (m.metadata or {}).get("cagent_name") == "range_summary"]
            check([m.metadata.get("summary_kind") for m in live] == ["L1"],
                  f"two 'default' summaries merged into an L1 ({[m.metadata.get('summary_kind') for m in live]})")
            cagent_adapter_module._make_model = saved_model_g

            section("G. a tier with kind ['L1','L2'] merges them jointly into L3")
            # History: [L3, L2, L1]. L2 + L1 together cross the joint threshold
            # and become one new L3; the old L3 in front is not swallowed. A
            # second tier then merges the two L3s into one.
            h_agent = await db.create_agent(AgentTemplate(
                name="joint", description="", agent_type=AgentType.TOOL_USE,
                system_prompt="You are a test agent.", tool_names=[],
                config={"tool_approvals": {},
                        "summary_tiers": [
                            {"kind": ["L1", "L2"], "into": "L3", "token_threshold": 60},
                            {"kind": "L3", "token_threshold": 60},
                        ]},
                openai_model="test-model"))
            async def summarizer_h(*, messages, tools, tool_choice=None):
                last = next((m["content"] for m in reversed(messages)
                             if m.get("role") == "user" and isinstance(m["content"], str)), "")
                if last.startswith("Summarize"):
                    return {"content": "x" * 45}
                return {"content": f"re: {last}"}

            saved_model_h = cagent_adapter_module._make_model
            cagent_adapter_module._make_model = lambda client, name: summarizer_h
            await db.create_session(h_agent.id, working_dir=tmp, session_id="h")
            await build_runner(await db.get_session("h"), h_agent, db, registry)

            async def seed_kind(sid, content, kind, at_hours):
                return await db.add_message(
                    sid, MessageRole.USER, content, created_at=T0 + timedelta(hours=at_hours),
                    metadata={"cagent_name": "range_summary", "replaced_message_ids": [],
                              "since": T0.isoformat(), "through_message_id": None, "summary_kind": kind})

            # Three ~35-token summaries, oldest first: L3, L2, L1.
            old_l3 = await seed_kind("h", "x" * 45, "L3", 1)
            l2 = await seed_kind("h", "x" * 45, "L2", 2)
            l1 = await seed_kind("h", "x" * 45, "L1", 3)
            # One merge pass: L2 + L1 become a new L3 (the old L3 in front
            # stays), then the second tier folds the two L3s into one.
            await registry.get("h").merge_summaries()
            rows = await db.get_messages("h", include_deleted=True)
            live = [m for m in rows if (m.metadata or {}).get("cagent_name") == "range_summary"
                    and m.deleted_at is None]
            live_kinds = [m.metadata.get("summary_kind") for m in live]
            check(live_kinds == ["L3"], f"L2 + L1 became an L3, then both L3s merged ({live_kinds})")
            check((await db.get_message(l2.id)).deleted_at is not None
                  and (await db.get_message(l1.id)).deleted_at is not None, "L2 and L1 were folded")
            check((await db.get_message(old_l3.id)).deleted_at is not None,
                  "the old L3 was folded into the final one, not left behind")
            intermediate = [m for m in rows if (m.metadata or {}).get("cagent_name") == "range_summary"
                            and {l2.id, l1.id} <= set((m.metadata or {}).get("replaced_message_ids") or [])]
            check(len(intermediate) == 1, "an intermediate L3 naming L2 and L1 was written")
            final = live[0]
            check({old_l3.id, intermediate[0].id} <= set(final.metadata.get("replaced_message_ids") or []),
                  f"the final L3 names the old L3 and the intermediate ({final.metadata.get('replaced_message_ids')})")
            cagent_adapter_module._make_model = saved_model_h

    finally:
        cagent_adapter_module._make_model = original
        for sid in list(getattr(registry, "_runners", {})):
            await registry.remove(sid)
    if FAILURES:
        print(f"\n{len(FAILURES)} CHECK(S) FAILED")
        return 1
    print("\nALL COMPRESS-AFTER-SUMMARY CHECKS PASSED")
    return 0


async def _joined_count(db, sid):
    # A joined branch_summary carries from_session_id (not an "own" row), and
    # once the host compresses it, it is soft-deleted under the summary: count
    # every ok join, deleted or not.
    return sum(1 for m in await db.get_messages(sid, include_deleted=True)
               if (m.metadata or {}).get("cagent_name") == "branch_summary"
               and not (m.metadata or {}).get("dropped"))


async def _async_len(coro):
    return len(await coro)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
