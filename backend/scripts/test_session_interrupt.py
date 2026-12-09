"""Offline checks for stopping a session: runner.interrupt, the HTTP route, the tool.

Three layers, no network and no live model:

  - SessionRunner.interrupt: cancels the running turn, drops queued turns,
    keeps queued compressions, leaves the session WAITING_USER and usable.
  - POST /sessions/{id}/interrupt: through the real FastAPI app, so auth,
    404s, the no-live-runner case and drop_queued=false are covered.
  - steward__stop_session: the plugin tool against a stub gateway, plus the
    one path that matters against a real runner — sending it "stop".

Run from backend/:  python scripts/test_session_interrupt.py
"""
import asyncio
import json
import os
import sys
from pathlib import Path

import httpx

import _common  # noqa: F401 — sys.path + logging
from _common import fail, ok, section, use_isolated_state

ROOT = use_isolated_state("augentia-interrupt-")
os.environ["AUGENTIA_AUTH_ENABLED"] = "false"

FAILURES: list[str] = []


def check(condition: bool, label: str) -> None:
    if condition:
        ok(label)
    else:
        fail(label)
        FAILURES.append(label)


BACKEND = Path(__file__).resolve().parent.parent
PLUGIN_DIR = BACKEND / "plugins" / "steward"


def scripted(*outputs):
    """A model callable that returns canned outputs in order."""
    queue = list(outputs)

    async def model(*, messages, tools, tool_choice=None):
        if not queue:
            return {"content": "done"}
        return queue.pop(0)

    return model


async def make_session(db, registry, wd, sid, model, tool_names=("write",)):
    import app.adapters.cagent_adapter as adapter_module

    from app.core.session_runtime import build_runner
    from app.models.domain import AgentTemplate, AgentType

    original = adapter_module._make_model
    adapter_module._make_model = lambda client, name: model
    try:
        agent = await db.create_agent(AgentTemplate(
            name=f"interrupt-{sid}", description="", agent_type=AgentType.TOOL_USE,
            system_prompt="You are a test agent.", tool_names=list(tool_names),
            config={"engine": "cagent"}, openai_model="test-model"))
        session = await db.create_session(agent.id, working_dir=str(wd), session_id=sid)
        runner = await build_runner(session, agent, db, registry)
    finally:
        adapter_module._make_model = original
    return session, runner


async def wait_until(predicate, timeout=10.0, interval=0.02):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return predicate()


# --------------------------------------------------------------- runner


async def test_runner_interrupt():
    section("runner.interrupt")
    from app.adapters.registry import AdapterRegistry
    from app.db.mock import MockMemoryDatabase
    from app.models.domain import SessionStatus

    db = MockMemoryDatabase()
    registry = AdapterRegistry()
    wd = ROOT / "wd-runner"
    wd.mkdir(parents=True, exist_ok=True)
    gate = asyncio.Event()

    async def slow_model(*, messages, tools, tool_choice=None):
        # Hold the turn open until the test stops it.
        await gate.wait()
        return {"content": "never happens"}

    session, runner = await make_session(db, registry, wd, "r-int", slow_model)
    registry.register(session.id, runner)
    await runner.start()

    await runner.submit("first turn")
    started = await wait_until(lambda: runner._turn_task is not None)
    check(started, "the turn starts and the runner reports it busy")
    await wait_until(
        lambda: True)  # status is written just before the task is created
    check((await db.get_session(session.id)).status == SessionStatus.RUNNING,
          "status is RUNNING while the turn runs")

    await runner.submit("queued 1")
    await runner.submit("queued 2")
    check(runner.has_turn, "queued turns keep it busy")

    result = await runner.interrupt()
    gate.set()

    check(result["cancelled"] is True, f"reports the running turn cancelled: {result}")
    check(result["dropped"] == 2, f"drops the two queued turns: {result}")
    check(result["status"] == "WAITING_USER", f"ends idle: {result}")
    check((await db.get_session(session.id)).status == SessionStatus.WAITING_USER,
          "the stored status is WAITING_USER")

    idle = await wait_until(lambda: not runner.has_turn)
    check(idle, "the queue is empty afterwards")

    # A stopped session must take new work, and its history must stay valid.
    runner._adapter._model = scripted({"content": "alive again"})
    await runner.submit("are you alive")
    ok_after = await wait_until(lambda: runner._turn_task is None and runner._inbox.empty())
    check(ok_after, "a follow-up turn runs")
    from app.adapters.cagent_store import AugentiaStore
    from cagent import Context

    store = AugentiaStore(db, session.id)
    records = await store.list_messages(session.id)
    try:
        Context(session.id, messages=records, system_prompt="x").model_messages()
        check(True, "history is still a valid conversation after the stop")
    except ValueError as exc:
        check(False, f"history needs recovery after the stop: {exc}")

    await runner.stop()

    # Nothing running: interrupt must say so instead of inventing work.
    idle_result = await runner.interrupt()
    check(idle_result == {"cancelled": False, "dropped": 0, "status": "WAITING_USER"},
          f"an idle session reports nothing to stop: {idle_result}")


async def test_interrupt_keeps_compression():
    """A queued compression is work that must still run, not a turn to drop."""
    section("interrupt keeps queued compressions")
    from app.adapters.registry import AdapterRegistry
    from app.db.mock import MockMemoryDatabase

    db = MockMemoryDatabase()
    registry = AdapterRegistry()
    wd = ROOT / "wd-compress"
    wd.mkdir(parents=True, exist_ok=True)
    gate = asyncio.Event()

    async def slow_model(*, messages, tools, tool_choice=None):
        await gate.wait()
        return {"content": "x"}

    session, runner = await make_session(db, registry, wd, "r-comp", slow_model)
    await runner.start()
    await runner.submit("turn")
    await wait_until(lambda: runner._turn_task is not None)
    queued_compress = asyncio.ensure_future(runner.compress())
    await runner.submit("queued turn")

    result = await runner.interrupt()
    gate.set()
    check(result["dropped"] == 1, f"only the user turn is dropped: {result}")
    try:
        await asyncio.wait_for(queued_compress, timeout=10)
        check(True, "the queued compression still runs")
    except (asyncio.TimeoutError, Exception) as exc:  # noqa: BLE001
        check(False, f"the queued compression was lost: {type(exc).__name__}: {exc}")
    await runner.stop()


# ------------------------------------------------------------ http route


def asgi_client():
    """An async client on the real app, without its lifespan.

    Skipping the lifespan is deliberate: init_db() would swap in the SQLite
    database named by the environment, and this script's sessions live in the
    module-level mock db that get_db() hands out when nothing has initialised
    one. The route under test needs no lifespan.
    """
    import app.main  # noqa: F401 — registers the routes
    from app.main import app

    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                             base_url="http://test")


async def test_http_route():
    section("POST /sessions/{id}/interrupt")
    from app.adapters.registry import get_registry
    from app.db.deps import get_db
    from app.models.domain import SessionStatus

    db = get_db()
    registry = get_registry()
    wd = ROOT / "wd-http"
    wd.mkdir(parents=True, exist_ok=True)
    gate = asyncio.Event()

    async def slow_model(*, messages, tools, tool_choice=None):
        await gate.wait()
        return {"content": "x"}

    session, runner = await make_session(db, registry, wd, "h-int", slow_model)
    registry.register(session.id, runner)
    await runner.start()
    await runner.submit("turn")
    await wait_until(lambda: runner.has_turn)

    async with asgi_client() as client:
        resp = await client.post(f"/api/v1/sessions/{session.id}/interrupt")
        check(resp.status_code == 200, f"200 on an interrupt: {resp.status_code} {resp.text[:120]}")
        body = resp.json()
        check(body.get("cancelled") is True and body.get("status") == "WAITING_USER",
              f"body reports the stop: {body}")

        missing = await client.post("/api/v1/sessions/nope-nope/interrupt")
        check(missing.status_code == 404, f"404 for an unknown session: {missing.status_code}")

        # No live runner: never rehydrate just to stop something.
        agent = await db.get_agent(session.agent_id)
        quiet = await db.create_session(agent.id, working_dir=str(wd), session_id="h-quiet")
        resp = await client.post(f"/api/v1/sessions/{quiet.id}/interrupt")
        check(resp.status_code == 200, "200 for an idle session")
        check(resp.json().get("cancelled") is False and "no live runner" in str(resp.json()),
              f"an idle session says nothing was running: {resp.json()}")
        try:
            registry.get(quiet.id)
            rehydrated = True
        except KeyError:
            rehydrated = False
        check(not rehydrated, "interrupting an idle session does not rebuild its runner")

    gate.set()
    await runner.stop()
    await db.update_session_status(session.id, SessionStatus.WAITING_USER)


async def test_http_drop_queued_false():
    section("drop_queued=false")
    from app.adapters.registry import get_registry
    from app.db.deps import get_db

    db, registry = get_db(), get_registry()
    wd = ROOT / "wd-narrow"
    wd.mkdir(parents=True, exist_ok=True)
    gate = asyncio.Event()

    async def slow_model(*, messages, tools, tool_choice=None):
        await gate.wait()
        return {"content": "x"}

    session, runner = await make_session(db, registry, wd, "h-narrow", slow_model)
    registry.register(session.id, runner)
    await runner.start()
    await runner.submit("turn")
    await wait_until(lambda: runner._turn_task is not None)
    await runner.submit("queued")

    async with asgi_client() as client:
        resp = await client.post(f"/api/v1/sessions/{session.id}/interrupt",
                                 json={"drop_queued": False})
        check(resp.status_code == 200, "200")
        body = resp.json()
        check(body.get("dropped") == 0, f"nothing dropped: {body}")
    still_queued = runner.has_turn
    check(still_queued, "the queued turn survives drop_queued=false")
    gate.set()
    await runner.stop()


async def test_tool_against_real_runner():
    """The whole chain: the tool's HTTP call reaches a real live runner."""
    section("tool -> HTTP -> real runner")
    from app.adapters.registry import get_registry
    from app.db.deps import get_db
    from app.models.domain import SessionStatus

    db, registry = get_db(), get_registry()
    wd = ROOT / "wd-chain"
    wd.mkdir(parents=True, exist_ok=True)
    gate = asyncio.Event()

    async def slow_model(*, messages, tools, tool_choice=None):
        await gate.wait()
        return {"content": "x"}

    session, runner = await make_session(db, registry, wd, "chain-1", slow_model)
    registry.register(session.id, runner)
    await runner.start()
    await runner.submit("a long job")
    await wait_until(lambda: runner._turn_task is not None)
    await runner.submit("a queued follow-up")
    check((await db.get_session(session.id)).status == SessionStatus.RUNNING,
          "the session is running before the tool call")

    instance = plugin_instance()
    real = httpx.AsyncClient

    def stub(**kw):
        # The plugin's own HTTP client, but talking to the real ASGI app.
        import app.main  # noqa: F401
        from app.main import app
        return real(transport=httpx.ASGITransport(app=app), base_url="http://test", **kw)

    class Ctx:
        global_config = {}
        session_id = "steward"

    httpx.AsyncClient = stub
    try:
        out = await instance.stop_session(Ctx(), session_id=session.id)
    finally:
        httpx.AsyncClient = real
        gate.set()

    check("cancelled the running turn" in out and "dropped 1 queued" in out,
          f"the tool stopped both the turn and the queued message: {out}")
    stopped = await wait_until(
        lambda: (s_done := True) and runner._turn_task is None and runner._inbox.empty())
    check(stopped, "the runner is idle afterwards")
    check((await db.get_session(session.id)).status == SessionStatus.WAITING_USER,
          f"status is WAITING_USER: {(await db.get_session(session.id)).status}")
    await runner.stop()


# ---------------------------------------------------------- plugin tool


def plugin_instance():
    from app.plugins.loader import import_plugin
    from app.plugins.manifest import read_manifest

    return import_plugin(read_manifest(PLUGIN_DIR), PLUGIN_DIR).instance


SESSIONS = [{"id": "s-live", "title": "working", "status": "RUNNING"},
            {"id": "s-idle", "title": "idle", "status": "WAITING_USER"}]


async def test_plugin_tool():
    section("steward__stop_session")
    instance = plugin_instance()
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = request.url.path
        if path == "/api/v1/sessions":
            return httpx.Response(200, json=SESSIONS)
        if request.url.host == "old-backend.test":
            return httpx.Response(405, json={"detail": "method not allowed"})
        if path.endswith("/interrupt") and request.method == "POST":
            body = json.loads(request.content or b"{}")
            if path.startswith("/api/v1/sessions/s-idle"):
                return httpx.Response(200, json={
                    "cancelled": False, "dropped": 0, "status": "WAITING_USER",
                    "detail": "no live runner: nothing was running in this process"})
            if body.get("drop_queued") is False:
                return httpx.Response(200, json={"cancelled": True, "dropped": 0,
                                                 "status": "WAITING_USER"})
            return httpx.Response(200, json={"cancelled": True, "dropped": 2,
                                             "status": "WAITING_USER"})
        return httpx.Response(200, json={"timeout_seconds": 20})

    class Ctx:
        global_config = {"endpoints": [
            {"name": "local", "base_url": "http://gw.test"},
            {"name": "old-backend", "base_url": "http://old-backend.test"}]}
        session_id = "steward"

    real = httpx.AsyncClient

    def stub(**kw):
        return real(transport=httpx.MockTransport(handler), **kw)

    async def run(**kwargs):
        httpx.AsyncClient = stub
        try:
            return await instance.stop_session(Ctx(), **kwargs)
        finally:
            httpx.AsyncClient = real

    out = await run(session_id="s-live")
    check(out.startswith("s-live") and "cancelled the running turn" in out
          and "dropped 2 queued" in out and "WAITING_USER" in out,
          f"reports both the cancel and the drop: {out}")
    post = [r for r in seen if r.method == "POST"]
    check(post and post[-1].url.path == "/api/v1/sessions/s-live/interrupt",
          "posts to the session's interrupt path")
    check(json.loads(post[-1].content) == {"drop_queued": True}, "drop_queued defaults to true")

    out = await run(session_id="s-live", drop_queued=False)
    check("dropped" not in out, f"drop_queued=false is passed through: {out}")

    out = await run(session_id="s-idle")
    check("was not running" in out and "no live runner" in out,
          f"an idle session is reported honestly: {out}")
    check("send_message" in out, "it points at the right tool instead of silently doing nothing")

    out = await run(session_id="zzz-zzz")
    check(out.startswith("Error:") and "no session matching" in out,
          f"a missing session is an error result: {out[:70]}")

    out = await run(session_id="s-live", endpoint="old-backend")
    check(out.startswith("Error:") and "does not have POST" in out,
          f"a 405 explains the backend is too old: {out[:80]}")



async def test_stale_status_is_corrected():
    """A status stuck at RUNNING with nothing actually running must be fixed.

    Otherwise "stop" reports status=RUNNING back to the steward, which reads
    as "still working" — the opposite of what the user asked for.
    """
    section("interrupt on a stale RUNNING status")
    from app.adapters.registry import AdapterRegistry
    from app.models.domain import SessionStatus
    from app.db.mock import MockMemoryDatabase

    db = MockMemoryDatabase()
    registry = AdapterRegistry()
    wd = ROOT / "wd-stale"
    wd.mkdir(parents=True, exist_ok=True)

    async def quick(*, messages, tools, tool_choice=None):
        return {"content": "done"}

    session, runner = await make_session(db, registry, wd, "r-stale", quick)
    # Nothing queued, nothing running, but the stored status says RUNNING (a
    # killed turn, a crash, a backend restart mid-turn).
    await db.update_session_status(session.id, SessionStatus.RUNNING)

    result = await runner.interrupt()
    check(result["cancelled"] is False and result["dropped"] == 0,
          f"nothing was running to cancel: {result}")
    check(result["status"] == "WAITING_USER",
          f"the stale RUNNING is corrected in the answer: {result}")
    check((await db.get_session(session.id)).status == SessionStatus.WAITING_USER,
          "the stale RUNNING is corrected in the database too")

    # An idle session that already reads WAITING_USER is left alone.
    plain, runner2 = await make_session(db, registry, wd, "r-idle", quick)
    before = (await db.get_session(plain.id)).status
    result2 = await runner2.interrupt()
    check(result2["status"] == before.value,
          f"an already-idle session keeps its status: {result2}")


def main() -> int:
    asyncio.run(test_runner_interrupt())
    asyncio.run(test_stale_status_is_corrected())
    asyncio.run(test_interrupt_keeps_compression())
    asyncio.run(test_http_route())
    asyncio.run(test_http_drop_queued_false())
    asyncio.run(test_tool_against_real_runner())
    asyncio.run(test_plugin_tool())
    if FAILURES:
        print(f"\n{len(FAILURES)} failure(s):")
        for item in FAILURES:
            print(f"  - {item}")
        return 1
    print("\nall checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
