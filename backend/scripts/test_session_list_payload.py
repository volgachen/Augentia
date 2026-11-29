"""Offline checks: the session list leaves the system prompt text out.

GET /sessions returned every session's system_prompt_snapshot; at a few
thousand characters each it was almost all of the payload (141 of 150 MB on a
deployment with ~9,300 sessions), and no list consumer reads it. The list now
skips it at the query; GET /sessions/{id} still returns it.

Fully isolated: temp SQLite + AUGENTIA_HOME, no network, no model calls.

Covers:
  - the list has no system_prompt_snapshot key; system_prompt_id is listed
  - every other field matches GET /sessions/{id} for the same session
  - GET /sessions/{id} still returns the full prompt
  - computed fields (pending_joins, DISPATCHING) are still filled in
  - deleted sessions stay out of the list
  - list_session_summaries leaves the snapshot None on SQLite and the mock,
    while list_sessions (used internally) still carries it

Run from backend/:  python scripts/test_session_list_payload.py
"""
import asyncio
import os
import sys

import _common  # noqa: F401 — sys.path + .env
from _common import fail, ok, section

_common.use_isolated_state("augentia-list-payload-")
os.environ["AUGENTIA_AUTH_ENABLED"] = "false"

FAILURES: list[str] = []
PROMPT = "You are a test agent. " + "x" * 5000


def check(cond: bool, msg: str) -> None:
    if cond:
        ok(msg)
    else:
        fail(msg)
        FAILURES.append(msg)


async def seed(db) -> dict[str, str]:
    """An agent, three sessions (one dispatching with a pending branch), one deleted."""
    from app.models.domain import AgentTemplate, AgentType

    agent = await db.create_agent(AgentTemplate(
        name="list-test", description="", agent_type=AgentType.TOOL_USE,
        system_prompt=PROMPT, tool_names=[], config={}, openai_model="test-model",
    ))
    plain = await db.create_session(agent.id, system_prompt_snapshot=PROMPT)
    source = await db.create_session(agent.id, system_prompt_snapshot=PROMPT)
    await db.update_session_dispatch_mode(source.id, True)
    branch = await db.create_session(
        agent.id, system_prompt_snapshot=PROMPT, join_into_session_id=source.id,
        branched_from_session_id=source.id)
    gone = await db.create_session(agent.id, system_prompt_snapshot=PROMPT)
    await db.soft_delete_session(gone.id)
    return {"plain": plain.id, "source": source.id, "branch": branch.id, "gone": gone.id}


async def test_db_layer(db, label: str) -> None:
    section(f"{label}: list_session_summaries vs list_sessions")
    ids = await seed(db)
    summaries = {s.id: s for s in await db.list_session_summaries()}
    full = {s.id: s for s in await db.list_sessions()}
    check(set(summaries) == set(full), f"{label}: both list the same sessions")
    check(ids["gone"] not in summaries, f"{label}: a deleted session is not listed")
    check(all(s.system_prompt_snapshot is None for s in summaries.values()),
          f"{label}: summaries carry no prompt text")
    check(full[ids["plain"]].system_prompt_snapshot == PROMPT,
          f"{label}: list_sessions still carries the prompt (internal callers)")
    same = all(
        summaries[i].model_dump(exclude={"system_prompt_snapshot"})
        == full[i].model_dump(exclude={"system_prompt_snapshot"})
        for i in summaries)
    check(same, f"{label}: every other field is identical")
    stored = await db.get_session(ids["plain"])
    check(stored.system_prompt_snapshot == PROMPT,
          f"{label}: listing did not touch the stored session")


def test_http() -> None:
    section("HTTP: GET /sessions vs GET /sessions/{id}")
    from fastapi.testclient import TestClient
    from app.main import app
    from app.db.deps import get_db

    with TestClient(app) as c:
        ids = c.portal.call(seed, get_db())  # on the app's event loop
        r = c.get("/api/v1/sessions")
        check(r.status_code == 200, "GET /sessions -> 200")
        listed = {s["id"]: s for s in r.json()}
        check(all("system_prompt_snapshot" not in s for s in listed.values()),
              "no listed session has a system_prompt_snapshot key")
        check(all(s.get("system_prompt_id") for s in listed.values()),
              "system_prompt_id is still listed")
        check(ids["gone"] not in listed, "a deleted session is not listed")

        one = c.get(f"/api/v1/sessions/{ids['plain']}").json()
        check(one.get("system_prompt_snapshot") == PROMPT,
              "GET /sessions/{id} still returns the full prompt")
        rest = {k: v for k, v in one.items() if k != "system_prompt_snapshot"}
        check(listed[ids["plain"]] == rest,
              "the listed session equals GET /sessions/{id} minus the prompt")

        src = listed[ids["source"]]
        check(src["pending_joins"] == 1 and src["status"] == "DISPATCHING",
              f"computed fields are filled in (pending_joins={src['pending_joins']}, "
              f"status={src['status']})")

        size = len(r.content)
        full_size = size + len(PROMPT.encode()) * len(listed)
        check(size < full_size / 5,
              f"payload {size} bytes, vs ~{full_size} with prompts")


async def _mock_suite() -> None:
    from app.db.mock import MockMemoryDatabase
    await test_db_layer(MockMemoryDatabase(), "mock")


async def _sqlite_suite() -> None:
    import tempfile
    from pathlib import Path
    from app.db.sqlite import SqliteDatabase

    with tempfile.TemporaryDirectory() as tmp:
        db = SqliteDatabase(Path(tmp) / "list.db")
        try:
            await test_db_layer(db, "sqlite")
        finally:
            await db.close()


def main() -> int:
    asyncio.run(_mock_suite())
    asyncio.run(_sqlite_suite())
    test_http()
    if FAILURES:
        print(f"\n{len(FAILURES)} CHECK(S) FAILED")
        return 1
    print("\nALL SESSION LIST PAYLOAD CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
