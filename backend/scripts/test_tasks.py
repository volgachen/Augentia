"""Ad-hoc verification of the task system against the mock DB.

Run from backend/:  python scripts/test_tasks.py
Part 1 (DB layer): create -> chain (blocked_by) -> list -> complete -> auto-unblock,
metadata merge/delete, delete cascade, and monotonic (no-reuse) ids. The DB
interface keeps these fields; only the tools stopped exposing them.
Part 2 (tool layer): the four task_* tools expose none of active_form / owner /
block fields in their schema or description, and create -> get -> list -> update
runs end to end through the real tool classes.
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import app.adapters.tools  # noqa: F401, E402 — registers the task tools
from app.adapters.tools.registry import load_tools  # noqa: E402
from app.db import deps  # noqa: E402
from app.db.mock import MockMemoryDatabase  # noqa: E402
from app.models.domain import TaskStatus  # noqa: E402


async def check_db_layer() -> None:
    db = MockMemoryDatabase()
    lst = "session-abc"

    t1 = await db.create_task(lst, "Build feature", "Implement the thing")
    t2 = await db.create_task(lst, "Write tests", "Cover the thing", active_form="Writing tests")
    assert (t1.id, t2.id) == ("1", "2"), (t1.id, t2.id)

    # t2 is blocked by t1
    await db.update_task(lst, t2.id, add_blocked_by=[t1.id])
    t1r = await db.get_task(lst, t1.id)
    t2r = await db.get_task(lst, t2.id)
    assert t2r.blocked_by == [t1.id], t2r.blocked_by
    assert t1r.blocks == [t2.id], t1r.blocks  # reciprocal wiring
    print("OK: dependency wired reciprocally")

    # complete t1 -> t2 should become unblocked in the open-blocker view
    await db.update_task(lst, t1.id, status=TaskStatus.COMPLETED)
    by_id = {t.id: t for t in await db.list_tasks(lst)}
    open_blockers = [
        b for b in by_id[t2.id].blocked_by
        if by_id[b].status != TaskStatus.COMPLETED
    ]
    assert open_blockers == [], "t2 should auto-unblock"
    print("OK: completed blocker drops off")

    # metadata merge + null-delete
    await db.update_task(lst, t2.id, metadata={"priority": "high", "tmp": 1})
    await db.update_task(lst, t2.id, metadata={"tmp": None, "owner_note": "x"})
    t2r = await db.get_task(lst, t2.id)
    assert t2r.metadata == {"priority": "high", "owner_note": "x"}, t2r.metadata
    print("OK: metadata merge + null-delete")

    # delete cascade: removing t1 strips refs from t2
    assert await db.delete_task(lst, t1.id) is True
    t2r = await db.get_task(lst, t2.id)
    assert t2r.blocked_by == [], t2r.blocked_by
    print("OK: delete cascade removed dangling ref")

    # monotonic ids: next create is higher than any used, even after delete
    t3 = await db.create_task(lst, "Third", "next id")
    assert t3.id == "3", t3.id
    print("OK: ids monotonic, not reused")

    # scoping: a different session has its own list + counter
    other = await db.create_task("session-xyz", "Other", "isolated")
    assert other.id == "1", other.id
    assert len(await db.list_tasks(lst)) == 2
    assert len(await db.list_tasks("session-xyz")) == 1
    print("OK: per-session isolation")


REMOVED = ("active_form", "owner", "blocks", "blocked_by", "add_blocks", "add_blocked_by")


async def check_tool_layer() -> None:
    db = MockMemoryDatabase()
    previous = deps._db
    deps._db = db
    try:
        create, update, get, lst = load_tools(["task_create", "task_update", "task_get", "task_list"])
        for tool in (create, update, get, lst):
            tool.session_id = "session-tools"
            props = tool.parameters_schema()["properties"]
            leaked = [f for f in REMOVED if f in props or f in tool.description]
            assert not leaked, f"{tool.name} still exposes {leaked}"
            for word in ("owner", "blocker", "blocked", "dependenc", "spinner"):
                assert word not in tool.description.lower(), f"{tool.name} description mentions {word!r}"
        assert sorted(create.parameters_schema()["properties"]) == ["description", "metadata", "subject"]
        assert sorted(update.parameters_schema()["properties"]) == [
            "description", "metadata", "status", "subject", "task_id"]
        assert sorted(get.parameters_schema()["properties"]) == ["task_id"]
        assert lst.parameters_schema()["properties"] == {}
        print("OK: task tools expose no active_form / owner / block fields in schema or description")

        out = await create.execute(subject="Build feature", description="Implement the thing")
        assert out == "Task #1 created successfully: Build feature", out
        out = await create.execute(subject="Write tests", description="Cover the thing", metadata={"priority": "high"})
        assert out.startswith("Task #2 created successfully: Write tests"), out

        out = await get.execute(task_id="1")
        assert out == "Task #1\n  subject: Build feature\n  status: pending\n  description: Implement the thing", out
        out = await get.execute(task_id="2")
        assert "metadata: {'priority': 'high'}" in out and "active_form" not in out and "owner" not in out, out

        out = await lst.execute()
        assert out == "#1 [pending] Build feature\n#2 [pending] Write tests", out

        out = await update.execute(task_id="1", status="in_progress")
        assert out == "Task #1 updated [in_progress] (updated: status)", out
        out = await update.execute(task_id="1", subject="Build the feature", description="Implement it fully")
        assert out == "Task #1 updated [in_progress] (updated: subject, description)", out
        out = await update.execute(task_id="1", metadata={"tmp": 1})
        assert "(updated: metadata)" in out and "owner" not in out and "add_" not in out, out
        out = await update.execute(task_id="99")
        assert out == "Error: Task #99 not found.", out
        out = await update.execute(task_id="1", status="bogus")
        assert out.startswith("Error: invalid status 'bogus'"), out

        # A DB row that still carries legacy fields must not leak them through the tools.
        legacy = await db.create_task("session-tools", "Legacy", "old row", active_form="Fixing")
        await db.update_task("session-tools", legacy.id, owner="someone", add_blocks=[legacy.id])
        out = await get.execute(task_id=legacy.id)
        assert "active_form" not in out and "owner" not in out and "blocks" not in out and "blocked_by" not in out, out
        out = await lst.execute()
        assert "owner" not in out and "blocked" not in out, out

        out = await update.execute(task_id="2", status="deleted")
        assert out == "Task #2 deleted.", out
        out = await lst.execute()
        assert "#2" not in out, out
        print("OK: create -> get -> list -> update -> delete through the tool layer; legacy fields stay hidden")
    finally:
        deps._db = previous


async def main() -> None:
    await check_db_layer()
    await check_tool_layer()
    print("\nALL CHECKS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
