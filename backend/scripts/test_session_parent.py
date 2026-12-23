"""Offline checks for PUT /sessions/{id}/parent (re-parent a session).

Isolated: temp SQLite + AUGENTIA_HOME via use_isolated_state, no network.
Drives the real FastAPI app through TestClient, and reads list_subagents'
own query (GET /sessions filtered by parent_session_id) the way the tool
does.

Covers:
  - attach a top-level session under another; GET /sessions/{id}, the
    session list and list_subagents all reflect it at once
  - change the parent, then detach with parent_session_id = None; same
    end state as DELETE /sessions/{id}/parent
  - self-parent -> 400, nothing written
  - cycle -> 400, nothing written: under its own child (A -> B, A under B)
    and under its own grandchild (A -> B -> C, A under C)
  - 404: unknown session, unknown parent, soft-deleted (closed) parent
  - working_dir and system_prompt_snapshot are untouched by a re-parent

Run from backend/:  python scripts/test_session_parent.py
"""
import sys

import _common  # noqa: F401 — sys.path + .env
from _common import fail, ok, section

_common.use_isolated_state("augentia-reparent-")

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

API = "/api/v1/sessions"
FAILURES: list[str] = []


def check(condition: bool, label: str) -> None:
    if condition:
        ok(label)
    else:
        fail(label)
        FAILURES.append(label)


def put_parent(c: TestClient, session_id: str, parent_id: str | None):
    return c.put(f"{API}/{session_id}/parent", json={"parent_session_id": parent_id})


def subagents_of(c: TestClient, parent_id: str) -> set[str]:
    """What list_subagents reports for parent_id (list_subagents.py:81-84)."""
    rows = c.get(API).json()
    return {s["id"] for s in rows if s.get("parent_session_id") == parent_id}


def make_agent(c: TestClient) -> str:
    r = c.post("/api/v1/agents", json={
        "name": "reparent", "agent_type": "tool_use", "system_prompt": "t", "tool_names": [],
    })
    assert r.status_code == 201, r.text
    return r.json()["id"]


def make_session(c: TestClient, agent_id: str, source_dir: str | None = None, **extra) -> dict:
    body: dict = {"agent_id": agent_id, **extra}
    if source_dir:
        body["source_dir"] = source_dir
    r = c.post(API, json=body)
    assert r.status_code == 201, r.text
    return r.json()


def test_attach_and_see_it() -> None:
    section("attach a top-level session under another")
    with TestClient(app) as c:
        agent = make_agent(c)
        a = make_session(c, agent)
        b = make_session(c, agent)
        check(a["parent_session_id"] is None and b["parent_session_id"] is None,
              "both start top-level")

        r = put_parent(c, a["id"], b["id"])
        check(r.status_code == 200 and r.json()["parent_session_id"] == b["id"],
              f"PUT -> 200 with parent_session_id set (got {r.status_code} {r.text[:120]})")
        check(c.get(f"{API}/{a['id']}").json()["parent_session_id"] == b["id"],
              "GET /sessions/{A} reflects the new parent")
        listed = {s["id"]: s for s in c.get(API).json()}
        check(listed[a["id"]]["parent_session_id"] == b["id"],
              "GET /sessions reflects the new parent")
        check(subagents_of(c, b["id"]) == {a["id"]},
              "list_subagents' query shows A under B at once")


def test_change_parent_and_detach() -> None:
    section("change the parent, then detach with None")
    with TestClient(app) as c:
        agent = make_agent(c)
        a = make_session(c, agent)
        b = make_session(c, agent)
        cc = make_session(c, agent)
        put_parent(c, a["id"], b["id"])

        r = put_parent(c, a["id"], cc["id"])
        check(r.status_code == 200 and r.json()["parent_session_id"] == cc["id"],
              "A moves from B to C")
        check(subagents_of(c, b["id"]) == set() and subagents_of(c, cc["id"]) == {a["id"]},
              "B no longer lists A, C does")

        # Setting the parent it already has is a no-op.
        before = c.get(f"{API}/{a['id']}").json()["updated_at"]
        r = put_parent(c, a["id"], cc["id"])
        check(r.status_code == 200 and r.json()["parent_session_id"] == cc["id"]
              and c.get(f"{API}/{a['id']}").json()["updated_at"] == before,
              "setting the same parent again is a no-op (updated_at unchanged)")

        r = put_parent(c, a["id"], None)
        check(r.status_code == 200 and r.json()["parent_session_id"] is None,
              "parent_session_id = None detaches A")
        check(subagents_of(c, cc["id"]) == set(), "C no longer lists A")

        # Detaching something that is already top-level is also a no-op.
        r = put_parent(c, a["id"], None)
        check(r.status_code == 200 and r.json()["parent_session_id"] is None,
              "detaching a top-level session is a no-op 200")

        # The DELETE route reaches the same end state.
        put_parent(c, a["id"], b["id"])
        r = c.delete(f"{API}/{a['id']}/parent")
        check(r.status_code == 200 and r.json()["parent_session_id"] is None
              and c.get(f"{API}/{a['id']}").json()["parent_session_id"] is None,
              "DELETE /parent leaves the same state as PUT None")


def test_self_parent() -> None:
    section("self-parent -> 400")
    with TestClient(app) as c:
        agent = make_agent(c)
        a = make_session(c, agent)
        r = put_parent(c, a["id"], a["id"])
        check(r.status_code == 400 and r.json()["detail"] == "session cannot be its own parent",
              f"A under A -> 400 (got {r.status_code} {r.text[:120]})")
        check(c.get(f"{API}/{a['id']}").json()["parent_session_id"] is None,
              "A is still top-level")


def test_cycle() -> None:
    section("cycle -> 400 (child and grandchild)")
    with TestClient(app) as c:
        agent = make_agent(c)
        a = make_session(c, agent)
        b = make_session(c, agent, parent_session_id=a["id"])
        cc = make_session(c, agent, parent_session_id=b["id"])
        # A -> B -> C
        check(b["parent_session_id"] == a["id"] and cc["parent_session_id"] == b["id"],
              "chain built: A -> B -> C")

        # A under its own child B.
        r = put_parent(c, a["id"], b["id"])
        check(r.status_code == 400 and r.json()["detail"] == "cannot set parent_session_id: would create a cycle",
              f"A under B (child) -> 400 (got {r.status_code} {r.text[:120]})")
        # A under its own grandchild C.
        r = put_parent(c, a["id"], cc["id"])
        check(r.status_code == 400 and r.json()["detail"] == "cannot set parent_session_id: would create a cycle",
              f"A under C (grandchild) -> 400 (got {r.status_code} {r.text[:120]})")
        # B under its own child C.
        r = put_parent(c, b["id"], cc["id"])
        check(r.status_code == 400, f"B under C (child) -> 400 (got {r.status_code})")

        now = {s["id"]: s["parent_session_id"] for s in c.get(API).json()}
        check(now[a["id"]] is None and now[b["id"]] == a["id"] and now[cc["id"]] == b["id"],
              "the chain A -> B -> C is intact after the refusals")

        # A sibling's subtree is fine to move under: not a cycle.
        d = make_session(c, agent)
        r = put_parent(c, d["id"], cc["id"])
        check(r.status_code == 200 and r.json()["parent_session_id"] == cc["id"],
              "an unrelated session under C is allowed (no cycle)")


def test_not_found() -> None:
    section("404: unknown session, unknown parent, closed parent")
    with TestClient(app) as c:
        agent = make_agent(c)
        a = make_session(c, agent)
        gone = make_session(c, agent)
        r = c.delete(f"{API}/{gone['id']}")
        assert r.status_code == 204, r.text

        r = put_parent(c, "does-not-exist", a["id"])
        check(r.status_code == 404, f"unknown session -> 404 (got {r.status_code})")
        r = put_parent(c, a["id"], "does-not-exist")
        check(r.status_code == 404 and "does-not-exist" in r.json()["detail"],
              f"unknown parent -> 404 naming it (got {r.status_code} {r.text[:120]})")
        r = put_parent(c, a["id"], gone["id"])
        check(r.status_code == 404,
              f"closed (soft-deleted) parent -> 404 (got {r.status_code} {r.text[:120]})")
        check(c.get(f"{API}/{a['id']}").json()["parent_session_id"] is None,
              "A is still top-level after the refusals")


def test_untouched_fields() -> None:
    section("working_dir and system_prompt_snapshot are untouched")
    with TestClient(app) as c:
        agent = make_agent(c)
        a = make_session(c, agent, source_dir=".")
        b = make_session(c, agent)
        # Give A a snapshot a re-parent must not lose or rewrite.
        r = c.put(f"{API}/{a['id']}/system-prompt", json={"system_prompt": "keep me"})
        assert r.status_code == 200, r.text
        before = c.get(f"{API}/{a['id']}").json()
        check(before["system_prompt_snapshot"] == "keep me", "A has a snapshot to protect")
        check(before["working_dir"] is not None, "A has a working dir to protect")

        r = put_parent(c, a["id"], b["id"])
        after = c.get(f"{API}/{a['id']}").json()
        check(r.status_code == 200 and after["parent_session_id"] == b["id"], "A is under B")
        check(after["working_dir"] == before["working_dir"], "working_dir unchanged")
        check(after["system_prompt_snapshot"] == before["system_prompt_snapshot"],
              "system_prompt_snapshot unchanged")
        check(after["system_prompt_id"] == before["system_prompt_id"],
              "system_prompt_id unchanged (no new prompt version)")

        r = put_parent(c, a["id"], None)
        after = c.get(f"{API}/{a['id']}").json()
        check(after["working_dir"] == before["working_dir"]
              and after["system_prompt_snapshot"] == before["system_prompt_snapshot"],
              "both unchanged after detaching too")


def main() -> int:
    test_attach_and_see_it()
    test_change_parent_and_detach()
    test_self_parent()
    test_cycle()
    test_not_found()
    test_untouched_fields()
    if FAILURES:
        print(f"\n{len(FAILURES)} failure(s):")
        for item in FAILURES:
            print(f"  - {item}")
        return 1
    print("\nall checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
