"""Offline checks: closing a session marks the session only; bulk close-before.

DELETE /sessions/{id} used to soft-delete every live message of the session as
well, at the same instant. Nothing needed that — every way of reading a
session's messages goes through the session — and it mixed "the session is
closed" into the rows' own deleted_at, which already means compressed, removed
by the user, or replaced by an edit. Now only the session row is marked.

POST /sessions/close-before closes every session whose last activity is before
a time, the same way DELETE does, skipping ones that must not be closed now.

Fully isolated: temp SQLite + AUGENTIA_HOME, scripted model, no network.

Covers:
  - DELETE: the session is hidden (404), its messages are left alone
  - after DELETE: a branch still borrows from it, a summary borrowed from it
    still expands; mock and SQLite agree
  - a session deleted the old way (rows marked too) still reads through a
    branch and a joined result (legacy data keeps working)
  - close-before: dry run (the default) changes nothing and reports the same
    counts as the real call; the cut is last_message_at, else created_at;
    strictly before; every closed session shares one deleted_at; runners are
    stopped; plugins hear session.deleted
  - skipped and counted: a running session, a watched one, one in dispatch
    mode, one with branch results still to come back
  - an unjoined branch older than the cut is joined as it closes
  - 400 for a time without a timezone or in the future
  - a second call finds nothing left to close
  - join_into_session_id: only that source's fork branches (not the source,
    not another source's branches, not a diverge branch of it, not unrelated
    sessions); before = now closes all of them; 404 for an unknown or deleted id

Run from backend/:  python scripts/test_close_sessions.py
"""
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone

import _common  # noqa: F401 — sys.path + .env
from _common import fail, ok, section

_common.use_isolated_state("augentia-close-")
os.environ["AUGENTIA_AUTH_ENABLED"] = "false"

FAILURES: list[str] = []
NOW = datetime.now(timezone.utc)
OLD = NOW - timedelta(days=30)
CUT = NOW - timedelta(days=7)


def check(cond: bool, msg: str) -> None:
    if cond:
        ok(msg)
    else:
        fail(msg)
        FAILURES.append(msg)


# ------------------------------------------------------------- db layer

async def _seed_borrow(db):
    """A source with a compressed range, and a branch borrowing all of it."""
    from app.models.domain import AgentTemplate, AgentType, MessageRole

    agent = await db.create_agent(AgentTemplate(
        name="close", description="", agent_type=AgentType.TOOL_USE,
        system_prompt="P", tool_names=[], config={}, openai_model="m"))
    src = await db.create_session(agent.id, system_prompt_snapshot="P")
    u1 = await db.add_message(src.id, MessageRole.USER, "old question")
    a1 = await db.add_message(src.id, MessageRole.AGENT, "old answer")
    summary = await db.add_message(src.id, MessageRole.USER, "SUMMARY",
                                   metadata={"cagent_name": "range_summary"})
    await db.soft_delete_messages(src.id, [u1.id, a1.id], metadata={"compressed_by": summary.id})
    await db.add_message(src.id, MessageRole.USER, "newer question")
    await asyncio.sleep(0.01)
    branch = await db.create_session(
        agent.id, system_prompt_snapshot="P",
        branched_from_session_id=src.id, branched_cutoff_at=datetime.now(timezone.utc))
    await db.add_message(branch.id, MessageRole.USER, "branch's own")
    return agent, src, branch, summary


async def test_delete_marks_session_only(db, label: str) -> None:
    section(f"{label}: deleting marks the session only")
    from app.routers.sessions import compressed_messages

    _, src, branch, summary = await _seed_borrow(db)
    live_before = [m.id for m in await db.get_own_messages(src.id)]
    all_before = {m.id: m.deleted_at for m in await db.get_own_messages(src.id, include_deleted=True)}
    await db.soft_delete_session(src.id)

    try:
        await db.get_session(src.id)
        check(False, f"{label}: the deleted session is hidden")
    except KeyError:
        check(True, f"{label}: the deleted session is hidden")
    live_after = [m.id for m in await db.get_own_messages(src.id)]
    check(live_after == live_before and len(live_after) == 2,
          f"{label}: its live messages are still live ({len(live_after)})")
    all_after = {m.id: m.deleted_at for m in await db.get_own_messages(src.id, include_deleted=True)}
    check(all_after == all_before,
          f"{label}: no message's deleted_at changed (compressed rows keep theirs)")

    texts = [m.content for m in await db.get_messages(branch.id)]
    check(texts == ["SUMMARY", "newer question", "branch's own"],
          f"{label}: the branch still borrows from it ({texts})")
    expanded = [m["content"] if isinstance(m, dict) else m.content
                for m in await compressed_messages(db, branch.id, summary.id)]
    check(expanded == ["old question", "old answer"],
          f"{label}: a borrowed summary still expands ({expanded})")


async def test_legacy_deleted_session(db, label: str) -> None:
    """Rows marked by the old soft_delete_session keep reading as before."""
    section(f"{label}: a session deleted the old way")
    _, src, branch, _ = await _seed_borrow(db)
    stamp = datetime.now(timezone.utc)
    live = [m.id for m in await db.get_own_messages(src.id)]
    await db.soft_delete_session(src.id, at=stamp)
    # What the old code also did: mark every live row with the same instant.
    # Written underneath the API, which refuses a deleted session.
    if hasattr(db, "_execute"):  # SQLite
        from app.db.sqlite import _iso
        db._execute("UPDATE messages SET deleted_at = ? WHERE session_id = ? AND id IN (%s)"
                    % ",".join("?" * len(live)), (_iso(stamp), src.id, *live))
    else:  # mock
        for m in db._messages[src.id]:
            if m.id in live:
                m.deleted_at = stamp
    check(not await db.get_own_messages(src.id),
          f"{label}: (setup) the source's rows are marked like the old delete did")
    texts = [m.content for m in await db.get_messages(branch.id)]
    check(texts == ["SUMMARY", "newer question", "branch's own"],
          f"{label}: a branch still borrows the old-way rows ({texts})")


async def _db_suites() -> None:
    import tempfile
    from pathlib import Path
    from app.db.mock import MockMemoryDatabase
    from app.db.sqlite import SqliteDatabase

    await test_delete_marks_session_only(MockMemoryDatabase(), "mock")
    await test_legacy_deleted_session(MockMemoryDatabase(), "mock")
    with tempfile.TemporaryDirectory() as tmp:
        db = SqliteDatabase(Path(tmp) / "close.db")
        try:
            await test_delete_marks_session_only(db, "sqlite")
            await test_legacy_deleted_session(db, "sqlite")
        finally:
            await db.close()


# ---------------------------------------------------------------- HTTP

def test_http() -> None:
    import app.adapters.cagent_adapter as cagent_module
    from fastapi.testclient import TestClient
    from app.main import app
    from app.adapters.registry import get_registry
    from app.db.deps import get_db
    from app.db.sqlite import _iso
    from app.models.domain import AgentTemplate, AgentType, MessageRole
    from app.plugins.host import get_plugin_host

    hold = asyncio.Event()

    async def model(*, messages, tools, tool_choice=None):
        last = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
        if isinstance(last, str) and last.startswith("hold"):
            await hold.wait()
        return {"content": f"done: {last}"}

    original = cagent_module._make_model
    cagent_module._make_model = lambda client, name: model
    try:
        with TestClient(app) as c:
            db, registry = get_db(), get_registry()
            heard: list[str] = []

            async def on_deleted(event):
                heard.append((event.data or {}).get("session_id"))

            get_plugin_host().event_bus.subscribe_to("session.deleted", on_deleted, owner="test")

            async def make_agent():
                return await db.create_agent(AgentTemplate(
                    name="close-http", description="", agent_type=AgentType.TOOL_USE,
                    system_prompt="P", tool_names=[], config={}, openai_model="m"))

            agent = c.portal.call(make_agent)

            def create(title: str) -> str:
                r = c.post("/api/v1/sessions", json={"agent_id": agent.id, "title": title})
                assert r.status_code == 201, r.text
                return r.json()["id"]

            def age(sid: str, *, last: datetime | None, created: datetime) -> None:
                # On the app's loop: the SQLite connection belongs to its thread.
                async def write():
                    db._execute("UPDATE sessions SET last_message_at = ?, created_at = ? WHERE id = ?",
                                (_iso(last) if last else None, _iso(created), sid))
                c.portal.call(write)

            def post(path: str, body: dict):
                return c.post(f"/api/v1/sessions{path}", json=body)

            section("HTTP: DELETE leaves the messages alone")
            sid = create("delete-me")
            c.portal.call(db.add_message, sid, MessageRole.USER, "hello")
            r = c.delete(f"/api/v1/sessions/{sid}")
            check(r.status_code == 204, "DELETE -> 204")
            check(c.get(f"/api/v1/sessions/{sid}").status_code == 404, "GET the session -> 404")
            rows = c.portal.call(lambda: db.get_own_messages(sid))
            check([m.content for m in rows] == ["hello"], "its message is not soft-deleted")
            check(sid in heard, "plugins heard session.deleted")

            section("HTTP: close-before — the candidates")
            old_idle = create("old idle")             # last message 30 days ago -> closed
            age(old_idle, last=OLD, created=OLD)
            no_msgs = create("old, never used")       # no messages, created 30 days ago -> closed
            age(no_msgs, last=None, created=OLD)
            recent = create("recent")                 # active yesterday -> kept
            age(recent, last=NOW - timedelta(days=1), created=OLD)
            at_cut = create("exactly at the cut")     # strictly before: kept
            age(at_cut, last=CUT, created=OLD)
            old_live = create("old but used today")   # created long ago, active now -> kept
            age(old_live, last=NOW, created=OLD)

            watched = create("old, watched")          # someone has it open -> skipped
            age(watched, last=OLD, created=OLD)
            busy = create("old, running")             # a turn in flight -> skipped
            age(busy, last=OLD, created=OLD)
            dispatcher = create("old, dispatch mode")  # dispatch mode on -> skipped
            age(dispatcher, last=OLD, created=OLD)
            r = c.put(f"/api/v1/sessions/{dispatcher}/dispatching", json={"enabled": True})
            check(r.status_code == 200, "dispatch mode turned on")

            # A source waiting on a branch: the source is skipped; the old
            # branch is closable and is joined as it closes.
            source = create("old, waiting on a branch")
            hold.clear()
            r = post(f"/{source}/fork-dispatch", {"messages": ["hold the branch"]})
            check(r.status_code == 202, "fork-dispatch -> 202")
            branch = r.json()["branches"][0]["session_id"]

            async def is_busy(sid):
                try:
                    return registry.get(sid).is_busy
                except KeyError:
                    return False

            def wait_busy(sid):
                for _ in range(150):
                    if c.portal.call(is_busy, sid):
                        return True
                    c.portal.call(asyncio.sleep, 0.02)
                return False

            # Age it only once its turn has written its user row (that row
            # moves last_message_at to now).
            check(wait_busy(branch), "the branch's turn is running")
            c.portal.call(asyncio.sleep, 0.1)
            age(source, last=OLD, created=OLD)
            age(branch, last=OLD, created=OLD)

            # The watched session: an open websocket on its runner.
            ws_cm = c.websocket_connect(f"/api/v1/sessions/{watched}/stream")
            ws_cm.__enter__()

            # The busy session: a turn blocked inside the model.
            r = c.post(f"/api/v1/sessions/{busy}/messages", json={"content": "hold this turn"})
            check(r.status_code == 202, "a turn started on the busy session")
            check(wait_busy(busy), "and it is busy")
            c.portal.call(asyncio.sleep, 0.1)
            age(busy, last=OLD, created=OLD)

            section("HTTP: close-before — validation")
            r = post("/close-before", {"before": "2026-11-01T00:00:00"})
            check(r.status_code == 400 and "timezone" in r.json()["detail"],
                  "a time without a timezone -> 400")
            r = post("/close-before", {"before": (NOW + timedelta(days=1)).isoformat()})
            check(r.status_code == 400, "a time in the future -> 400")

            section("HTTP: close-before — dry run (the default)")
            r = post("/close-before", {"before": CUT.isoformat()})
            check(r.status_code == 200, "dry run -> 200")
            dry = r.json()
            check(dry["dry_run"] is True and dry["closed"] == 0 and dry["deleted_at"] is None,
                  "dry run is the default and closes nothing")
            check(set(dry["sample"]) == {old_idle, no_msgs},
                  f"would close the two idle old sessions ({len(dry['sample'])})")
            check(dry["would_close"] == 2, f"would_close = 2 ({dry['would_close']})")
            check(dry["skipped"] == {"busy": 2, "watched": 1, "dispatching": 2},
                  f"skips counted by reason ({dry['skipped']})")
            check(set(dry["skipped_sample"]["busy"]) == {busy, branch}
                  and dry["skipped_sample"]["watched"] == [watched]
                  and set(dry["skipped_sample"]["dispatching"]) == {dispatcher, source},
                  "and each skipped session is under its reason")
            check(dry["matched"] == 7, f"matched counts closable + skipped ({dry['matched']})")
            for s in (old_idle, no_msgs):
                check(c.get(f"/api/v1/sessions/{s}").status_code == 200,
                      f"after the dry run {s[:8]} is still there")

            section("HTTP: close-before — for real")
            heard.clear()
            r = post("/close-before", {"before": CUT.isoformat(), "dry_run": False})
            check(r.status_code == 200, "close-before -> 200")
            real = r.json()
            check(real["closed"] == 2 and real["would_close"] == 2 and not real["failed"],
                  f"closed the two the dry run named ({real['closed']}, failed={real['failed']})")
            check(real["skipped"] == dry["skipped"], "skips match the dry run")
            for s in (old_idle, no_msgs):
                check(c.get(f"/api/v1/sessions/{s}").status_code == 404, f"{s[:8]} is closed")
            for s in (recent, at_cut, old_live, watched, busy, dispatcher, source, branch):
                check(c.get(f"/api/v1/sessions/{s}").status_code == 200, f"{s[:8]} is kept")
            def deleted_session(sid):
                # portal.call passes positional arguments only.
                return c.portal.call(lambda: db.get_session(sid, include_deleted=True))

            stamps = {deleted_session(s).deleted_at for s in (old_idle, no_msgs)}
            check(len(stamps) == 1, "the batch shares one deleted_at")
            check(real["deleted_at"] is not None, "and the response reports it")
            check(set(heard) == {old_idle, no_msgs}, "plugins heard session.deleted for each")
            check(not any(_registered(registry, s) for s in (old_idle, no_msgs)),
                  "their runners were stopped")
            listed = {s["id"] for s in c.get("/api/v1/sessions").json()}
            check(not ({old_idle, no_msgs} & listed), "the list no longer shows them")

            section("HTTP: close-before — the held turns end, then the rest can go")
            hold.set()
            ws_cm.__exit__(None, None, None)

            async def joined(sid):
                return bool((await db.get_session(sid, include_deleted=True)).joined_message_id)
            async def idle(sid):
                try:
                    return not registry.get(sid).is_busy
                except KeyError:
                    return True
            for _ in range(250):
                if c.portal.call(joined, branch) and c.portal.call(idle, busy):
                    break
                c.portal.call(asyncio.sleep, 0.02)
            check(c.portal.call(joined, branch), "the branch's result joined back")
            # Turns move last_message_at to now: age them again.
            for s in (busy, watched, source, branch):
                age(s, last=OLD, created=OLD)
            r = post("/close-before", {"before": CUT.isoformat(), "dry_run": False})
            second = r.json()
            check(set(second["sample"]) == {watched, busy, source, branch},
                  f"the formerly skipped ones are closed now ({len(second['sample'])})")
            check(second["skipped"] == {"dispatching": 1},
                  f"only the dispatch-mode session is still skipped ({second['skipped']})")

            src_rows = c.portal.call(lambda: db.get_own_messages(source))
            check(any((m.metadata or {}).get("joined_from") for m in src_rows),
                  "the closed source keeps the joined branch result in its rows")

            r = post("/close-before", {"before": CUT.isoformat(), "dry_run": False})
            again = r.json()
            check(again["matched"] == 1 and again["closed"] == 0,
                  "a third call finds nothing left to close")

            test_join_into_filter(c, post, create, age)
    finally:
        cagent_module._make_model = original


def test_join_into_filter(c, post, create, age) -> None:
    """close-before with join_into_session_id: one source's fork branches only."""
    section("HTTP: close-before — join_into_session_id")
    from app.db.deps import get_db

    db = get_db()

    def joined(sid):
        async def read():
            return bool((await db.get_session(sid, include_deleted=True)).joined_message_id)
        return c.portal.call(read)

    def dispatch(source: str, n: int) -> list[str]:
        r = post(f"/{source}/fork-dispatch", {"messages": [f"task {i}" for i in range(n)]})
        assert r.status_code == 202, r.text
        ids = [b["session_id"] for b in r.json()["branches"]]
        for _ in range(250):
            if all(joined(i) for i in ids):
                break
            c.portal.call(asyncio.sleep, 0.02)
        return ids

    mine = create("source A")
    other = create("source B")
    unrelated = create("unrelated, old")
    mine_old = dispatch(mine, 2)
    mine_new = dispatch(mine, 1)
    other_old = dispatch(other, 1)
    check(all(joined(i) for i in mine_old + mine_new + other_old), "(setup) every branch joined")
    for s in (mine, other, unrelated, *mine_old, *other_old):
        age(s, last=OLD, created=OLD)
    # A diverge branch of the source: borrows from it but does not join into
    # it, so the filter leaves it alone.
    r = c.post(f"/api/v1/sessions/{mine}/messages",
               json={"content": "a turn to diverge at"})
    check(r.status_code == 202, "(setup) a turn on source A")
    for _ in range(250):
        rows = c.get(f"/api/v1/sessions/{mine}/messages").json()
        if any(m["role"] == "agent" for m in rows if "joined_from" not in (m.get("metadata") or {})):
            break
        c.portal.call(asyncio.sleep, 0.02)
    rows = c.get(f"/api/v1/sessions/{mine}/messages").json()
    at = next(m["id"] for m in reversed(rows) if m["role"] == "user")
    r = c.post(f"/api/v1/sessions/{mine}/messages/{at}/diverge", json={})
    check(r.status_code == 201, "(setup) a diverge branch of source A")
    diverged = r.json()["id"]
    age(diverged, last=OLD, created=OLD)
    age(mine, last=OLD, created=OLD)

    r = post("/close-before", {"before": "2026-01-01T00:00:00+00:00",
                               "join_into_session_id": "no-such-session"})
    check(r.status_code == 404, "an unknown join_into_session_id -> 404")

    r = post("/close-before", {"before": CUT.isoformat(), "join_into_session_id": mine})
    dry = r.json()
    check(r.status_code == 200 and dry["join_into_session_id"] == mine,
          "dry run echoes join_into_session_id")
    check(set(dry["sample"]) == set(mine_old) and dry["matched"] == 2,
          f"only source A's old branches match ({dry['matched']})")

    r = post("/close-before", {"before": CUT.isoformat(), "join_into_session_id": mine,
                               "dry_run": False})
    real = r.json()
    check(real["closed"] == 2, f"closed source A's two old branches ({real['closed']})")
    for s in mine_old:
        check(c.get(f"/api/v1/sessions/{s}").status_code == 404, f"branch {s[:8]} is closed")
    for s, label in ((mine, "source A itself"), (mine_new[0], "source A's recent branch"),
                     (other, "source B"), (other_old[0], "source B's old branch"),
                     (unrelated, "an unrelated old session"), (diverged, "a diverge branch of A")):
        check(c.get(f"/api/v1/sessions/{s}").status_code == 200, f"{label} is kept")

    r = post("/close-before", {"before": datetime.now(timezone.utc).isoformat(),
                               "join_into_session_id": mine, "dry_run": False})
    check(r.json()["closed"] == 1 and c.get(f"/api/v1/sessions/{mine_new[0]}").status_code == 404,
          "before = now closes the rest of source A's branches")
    check(c.get(f"/api/v1/sessions/{mine}").status_code == 200, "and source A still stays")

    c.delete(f"/api/v1/sessions/{other}")
    r = post("/close-before", {"before": CUT.isoformat(), "join_into_session_id": other})
    check(r.status_code == 404, "a deleted join_into_session_id -> 404")


def _registered(registry, sid: str) -> bool:
    try:
        registry.get(sid)
        return True
    except KeyError:
        return False


def main() -> int:
    asyncio.run(_db_suites())
    test_http()
    if FAILURES:
        print(f"\n{len(FAILURES)} CHECK(S) FAILED")
        return 1
    print("\nALL CLOSE SESSION CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
