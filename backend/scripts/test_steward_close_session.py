"""Checks for steward__close_session (plugins/steward/plugin.py).

Closing a session is its resignation: irreversible, and afterwards every read
of it answers 404. So the tool must refuse — and close nothing — on each of
the five conditions below, and must close only when all five pass:

  a. the session exists and is not already closed
  b. its status is not RUNNING / INITIALIZING / COMPRESSING / WAITING_CONFIRM
  c. it has no open child sessions
  d. handover_path is an existing, non-empty file on this machine
  e. the target is not the calling session

Offline (the default) the backend is an httpx.MockTransport stub, the same way
test_plugin_steward.py drives the other tools. Every refusal is also checked
for the one thing that matters most: no DELETE reached the backend.

  python scripts/test_steward_close_session.py

--live runs the same five refusals and the success path against the running
gateway, on throwaway sessions this script creates itself (title prefix
zz-close-test-) and closes afterwards. It never touches any other session.

  python scripts/test_steward_close_session.py --live [--base-url http://localhost:12598]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
import uuid
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import _common  # noqa: F401 — sys.path + logging
from _common import fail, info, ok, section  # noqa: E402

import httpx  # noqa: E402

FAILURES: list[str] = []
PLUGIN_DIR = Path(__file__).resolve().parent.parent / "plugins" / "steward"
_LOADED: dict = {}
ENDPOINT = "http://a.test"


def load():
    """Import the plugin the way the host does."""
    if _LOADED:
        return _LOADED
    from app.plugins.loader import import_plugin
    from app.plugins.manifest import read_manifest

    imported = import_plugin(read_manifest(PLUGIN_DIR), PLUGIN_DIR)
    _LOADED.update(instance=imported.instance,
                   capabilities=imported.capabilities,
                   client=sys.modules["augentia_plugins.steward.client"])
    return _LOADED


def check(condition: bool, label: str) -> None:
    if condition:
        ok(label)
    else:
        fail(label)
        FAILURES.append(label)


# ---- offline stub -----------------------------------------------------------

CALLER = "orchestrator-session"


class Ctx:
    """The slice of ToolContext the tool uses."""

    def __init__(self, session_id: str = CALLER):
        self.global_config = {"endpoints": [{"name": "alpha", "base_url": ENDPOINT}],
                              "default_endpoint": "alpha", "timeout_seconds": 5}
        self.session_id = session_id


def row(sid: str, title: str, status: str, parent: str | None = None) -> dict:
    return {"id": sid, "title": title, "agent_id": "main-agent", "status": status,
            "parent_session_id": parent, "dispatch_mode": False,
            "created_at": "2026-12-01T09:00:00Z", "last_message_at": "2026-12-01T10:00:00Z",
            "deleted_at": None}


IDLE = row("s-idle-0001", "临时工 A", "WAITING_USER")
BUSY = row("s-busy-0001", "正在跑", "RUNNING")
PARENT = row("s-parent-001", "有孩子的", "WAITING_USER")
CHILD = row("s-child-0001", "孩子", "WAITING_USER", parent="s-parent-001")
SESSIONS = [IDLE, BUSY, PARENT, CHILD]


class Stub:
    """What the backend would answer, plus a record of what was asked of it.

    GET /sessions lists open sessions only (the real list_sessions filters
    deleted_at IS NULL), which is why a closed id cannot be resolved.
    """

    def __init__(self, sessions: list[dict]):
        self.sessions = sessions
        self.deletes: list[str] = []
        self.closed: set[str] = set()

    def open_sessions(self) -> list[dict]:
        return [s for s in self.sessions if s["id"] not in self.closed]

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/sessions" and request.method == "GET":
            return httpx.Response(200, json=self.open_sessions())
        if path.startswith("/api/v1/sessions/"):
            sid = path[len("/api/v1/sessions/"):]
            if request.method == "DELETE":
                if sid not in {s["id"] for s in self.open_sessions()}:
                    return httpx.Response(404, json={"detail": f"Session '{sid}' not found"})
                self.deletes.append(sid)
                self.closed.add(sid)
                return httpx.Response(204)
            if request.method == "GET":
                for s in self.open_sessions():
                    if s["id"] == sid:
                        return httpx.Response(200, json=s)
                return httpx.Response(404, json={"detail": f"Session '{sid}' not found"})
        return httpx.Response(404, json={"detail": "not found"})


async def call(ctx: Ctx, stub: Stub, **kwargs) -> str:
    """Run close_session with httpx pointed at the stub."""
    instance = load()["instance"]
    real = httpx.AsyncClient

    def factory(**kw):
        return real(transport=httpx.MockTransport(stub.handler), **kw)

    httpx.AsyncClient = factory
    try:
        return await instance.close_session(ctx, **kwargs)
    finally:
        httpx.AsyncClient = real


def handover(tmp: str, name: str = "h.md", text: str = "# 交接\n做过什么…") -> str:
    p = Path(tmp) / name
    p.write_text(text, encoding="utf-8")
    return str(p)


async def test_offline(tmp: str) -> None:
    section("close_session: offline, stub backend")
    good = handover(tmp)
    assert Path(good).is_absolute() and Path(good).stat().st_size > 0

    # ---- a. unknown / already closed --------------------------------------
    stub = Stub(SESSIONS)
    out = await call(Ctx(), stub, session_id="no-such-session", handover_path=good)
    check(out.startswith("Error:") and "no session matching" in out
          and "closed or deleted" in out,
          "a. unknown id -> refused, says it may be closed or deleted")
    check(stub.deletes == [], "a. unknown id -> no DELETE sent")

    stub = Stub(SESSIONS)
    stub.closed.add("s-idle-0001")  # closed earlier; no longer listed
    out = await call(Ctx(), stub, session_id="s-idle-0001", handover_path=good)
    check(out.startswith("Error:") and stub.deletes == [],
          "a. already closed id -> refused (not listed), no DELETE sent")

    stub = Stub(SESSIONS)
    out = await call(Ctx(), stub, session_id="", handover_path=good)
    check(out == "Error: session_id must not be empty." and stub.deletes == [],
          "a. empty session_id -> refused")

    # ---- b. busy statuses ----------------------------------------------------
    for status in ("RUNNING", "INITIALIZING", "COMPRESSING", "WAITING_CONFIRM"):
        stub = Stub(SESSIONS)
        for s in stub.sessions:
            if s["id"] == "s-busy-0001":
                s["status"] = status
        out = await call(Ctx(), stub, session_id="s-busy-0001", handover_path=good)
        check(out.startswith("Error:") and status in out and "stop_session" in out
              and stub.deletes == [],
              f"b. {status} -> refused, points at stop_session, no DELETE sent")

    # ---- c. open children ----------------------------------------------------
    stub = Stub(SESSIONS)
    out = await call(Ctx(), stub, session_id="s-parent-001", handover_path=good)
    check(out.startswith("Error:") and "child session" in out
          and "s-child-0001" in out and "孩子" in out and "does not cascade" in out,
          "c. open child -> refused, lists the child's id and title")
    check(stub.deletes == [], "c. open child -> no DELETE sent")

    # ---- d. handover document ------------------------------------------------
    stub = Stub(SESSIONS)
    out = await call(Ctx(), stub, session_id="s-idle-0001",
                     handover_path=str(Path(tmp) / "missing.md"))
    check(out.startswith("Error:") and "not found" in out and stub.deletes == [],
          "d. missing handover file -> refused, no DELETE sent")

    stub = Stub(SESSIONS)
    out = await call(Ctx(), stub, session_id="s-idle-0001",
                     handover_path=handover(tmp, "empty.md", ""))
    check(out.startswith("Error:") and "empty" in out and stub.deletes == [],
          "d. empty handover file -> refused, no DELETE sent")

    stub = Stub(SESSIONS)
    out = await call(Ctx(), stub, session_id="s-idle-0001", handover_path="relative/h.md")
    check(out.startswith("Error:") and "absolute" in out and stub.deletes == [],
          "d. relative handover_path -> refused, no DELETE sent")

    # ---- e. the caller itself ------------------------------------------------
    stub = Stub(SESSIONS + [row(CALLER, "编排者自己", "WAITING_USER")])
    out = await call(Ctx(), stub, session_id=CALLER, handover_path=good)
    check(out.startswith("Error:") and "cannot close itself" in out and stub.deletes == [],
          "e. caller's own id -> refused, no DELETE sent")

    stub = Stub(SESSIONS + [row(CALLER, "编排者自己", "WAITING_USER")])
    out = await call(Ctx(), stub, session_id="编排者自己", handover_path=good)
    check(out.startswith("Error:") and "cannot close itself" in out and stub.deletes == [],
          "e. caller by title -> refused too (resolved, then recognised)")

    # ---- success -------------------------------------------------------------
    stub = Stub(SESSIONS)
    out = await call(Ctx(), stub, session_id="s-idle-0001", handover_path=good)
    check(not out.startswith("Error:") and stub.deletes == ["s-idle-0001"],
          "success: exactly one DELETE sent")
    check("s-idle-0001" in out and "临时工 A" in out and "status was WAITING_USER" in out
          and good in out,
          f"success: names id, title, prior status and handover path: {out[:120]}")

    # A prefix and a title resolve to the same session, like the other tools.
    stub = Stub(SESSIONS)
    out = await call(Ctx(), stub, session_id="s-idle", handover_path=good)
    check(stub.deletes == ["s-idle-0001"], "success: id prefix resolves")
    stub = Stub(SESSIONS)
    out = await call(Ctx(), stub, session_id="临时工 A", handover_path=good)
    check(stub.deletes == ["s-idle-0001"], "success: exact title resolves")

    # Closed = gone from the lists, so a second close is refused like an unknown id.
    stub = Stub(SESSIONS)
    await call(Ctx(), stub, session_id="s-idle-0001", handover_path=good)
    out = await call(Ctx(), stub, session_id="s-idle-0001", handover_path=good)
    check(out.startswith("Error:") and stub.deletes == ["s-idle-0001"],
          "after closing: a second close is refused, still one DELETE in total")

    # A child is closable once its own children are gone, in any order.
    stub = Stub(SESSIONS)
    await call(Ctx(), stub, session_id="s-child-0001", handover_path=good)
    out = await call(Ctx(), stub, session_id="s-parent-001", handover_path=good)
    check(stub.deletes == ["s-child-0001", "s-parent-001"],
          "child closed first, then the parent closes: closes cascade neither way")

    # Refusals must not depend on the order the checks run in: a busy parent
    # with a bad handover path is still refused, and still sends no DELETE.
    stub = Stub(SESSIONS)
    out = await call(Ctx(), stub, session_id="s-busy-0001",
                     handover_path=str(Path(tmp) / "missing.md"))
    check(out.startswith("Error:") and stub.deletes == [],
          "several problems at once -> refused, no DELETE sent")


# ---- live -------------------------------------------------------------------

async def _live(base_url: str) -> int:
    """The five refusals and one success against the running gateway.

    Only sessions this function creates (title prefix zz-close-test-) are
    ever closed or messaged. The caller context is a made-up id, so the
    self-close check is exercised through a real session created here.
    """
    section("close_session: live, against " + base_url)
    client = load()["client"].Client.from_config(
        {"endpoints": [{"name": "live", "base_url": base_url}], "default_endpoint": "live"})
    ep = client.resolve()
    created: list[str] = []
    tmp = tempfile.mkdtemp(prefix="steward-close-")
    good = handover(tmp)

    async def mk(title: str, **extra) -> str:
        body = {"agent_id": "work-assistant", "title": f"zz-close-test-{title}", **extra}
        r = await client.post(ep, "/api/v1/sessions", body)
        created.append(r["id"])
        return r["id"]

    async def close(sid: str, path: str = good, caller: str | None = None) -> tuple[str, bool]:
        # Run the real tool against the real gateway, with a Ctx whose
        # session_id is the caller (so the self-close check is real).
        ctx = Ctx(session_id=caller or "live-test-caller")
        ctx.global_config = {"endpoints": [{"name": "live", "base_url": base_url}],
                             "default_endpoint": "live", "timeout_seconds": 20}
        return await load()["instance"].close_session(ctx, session_id=sid, handover_path=path), True

    try:
        idle = await mk("idle")
        parent = await mk("parent")
        child = await mk("child", parent_session_id=parent)

        out, _ = await close("zz-close-test-no-such", good)
        check(out.startswith("Error:") and "no session matching" in out,
              "a. live: unknown title -> refused")

        out, _ = await close(parent, good)
        check(out.startswith("Error:") and "child session" in out and child in out,
              "c. live: parent with open child -> refused, child listed")

        out, _ = await close(idle, str(Path(tmp) / "missing.md"))
        check(out.startswith("Error:") and "not found" in out,
              "d. live: missing handover file -> refused")

        out, _ = await close(child, good, caller=child)
        check(out.startswith("Error:") and "cannot close itself" in out,
              "e. live: caller's own id -> refused")

        out, _ = await close(child, good)
        check(not out.startswith("Error:") and child in out,
              f"live: child closes once it has no children: {out[:100]}")
        out, _ = await close(parent, good)
        check(not out.startswith("Error:") and parent in out,
              f"live: parent closes after its child: {out[:100]}")

        out, _ = await close(idle, good)
        check(not out.startswith("Error:") and "status was" in out,
              f"live: plain idle session closes: {out[:100]}")
        out, _ = await close(idle, good)
        check(out.startswith("Error:"), "live: closing twice -> refused the second time")

        # b. a RUNNING session is refused. Getting one into RUNNING needs a
        #    turn that lasts long enough to be seen; if the model answers
        #    before we look, the check is reported as skipped, not passed.
        busy = await mk("busy")
        await client.post(ep, f"/api/v1/sessions/{busy}/messages",
                          {"content": "不要调用任何工具。请用中文写一篇 1500 字的短文，介绍中国的二十四节气。"})
        seen_busy = False
        for _ in range(40):
            s = await client.session(ep, busy)
            if s.get("status") in ("RUNNING", "INITIALIZING", "COMPRESSING", "WAITING_CONFIRM"):
                seen_busy = True
                out, _ = await close(busy, good)
                check(out.startswith("Error:") and s["status"] in out and "stop_session" in out,
                      f"b. live: {s['status']} -> refused, points at stop_session")
                break
            if s.get("status") == "WAITING_USER" and _ > 3:
                break
            await asyncio.sleep(0.2)
        if not seen_busy:
            info("b. live: could not catch the session in a busy status (turn too fast); "
                 "covered offline")
        # Whatever state it is in, wait for it to settle, then close it.
        for _ in range(150):
            s = await client.session(ep, busy)
            if s.get("status") in ("WAITING_USER", "COMPLETED", "ERROR"):
                break
            await asyncio.sleep(0.5)
        out, _ = await close(busy, good)
        check(not out.startswith("Error:"), f"live: busy session closes once idle: {out[:100]}")
    finally:
        # Close whatever is left, directly; never anything not created here.
        for sid in created:
            try:
                await client.delete(ep, f"/api/v1/sessions/{sid}")
            except Exception as exc:  # already closed is fine
                info(f"cleanup {sid[:8]}: {exc}")
        left = [s for s in await client.sessions(ep) if s["id"] in set(created)]
        check(not left, f"live: every test session closed ({len(created)} created)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--live", action="store_true",
                        help="also run against the running gateway, on throwaway sessions")
    parser.add_argument("--base-url", default="http://localhost:12598")
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="steward-close-offline-") as tmp:
        asyncio.run(test_offline(tmp))

    if args.live:
        asyncio.run(_live(args.base_url))

    if FAILURES:
        print(f"\n{len(FAILURES)} failure(s):")
        for item in FAILURES:
            print(f"  - {item}")
        return 1
    print("\nall checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
