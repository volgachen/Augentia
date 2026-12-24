"""Offline checks for console messages injected into a running turn.

A console message (no from_session_id) sent while a session's turn is
running may be handed to that turn for its next model step instead of
waiting as the next turn. Everything here runs in-process on a mock
database with a scripted model; no network, no live model.

What is covered:

  - HTTP POST /messages and the WS stream: mode auto / inject / queue,
    the receipt (status, client_id, queued_turns), and that a message from
    another session (from_session_id) is always queued.
  - Two injections between tool execution and the next model call (one with
    an image): the next model call sees both, each saved as its own user
    row with its own id, the USER frames carry client_id and message_id,
    and CAgent's own pending_messages (approval note) still pops one per step.
  - Plain-text completion and the last step of a turn: the message is not
    handed to a turn that is ending; it runs as the next turn, in order,
    and nothing is lost.
  - WAITING_CONFIRM: console input waits as the next turn; the confirm
    panel's note still goes through pending_messages.
  - cancel_turn (the console's Stop): injections the turn did not deliver
    run first in the next turn, ahead of turns queued behind them.
  - POST /interrupt: injections not delivered are saved before the
    cancelled turn's turn_end, the session ends idle, queued turns are
    dropped.

Run from backend/:  python scripts/test_mid_turn_injection.py
"""
import asyncio
import json
from contextlib import asynccontextmanager
import os
import sys

import httpx

import _common  # noqa: F401 — sys.path + logging
from _common import fail, ok, section, use_isolated_state

ROOT = use_isolated_state("augentia-inject-")
os.environ["AUGENTIA_AUTH_ENABLED"] = "false"

FAILURES: list[str] = []


def check(condition: bool, label: str) -> None:
    if condition:
        ok(label)
    else:
        fail(label)
        FAILURES.append(label)


TOOL_CALL = {"role": "assistant", "content": "", "tool_calls": [
    {"id": "call_1", "name": "write", "arguments": {"file_path": "probe.txt", "content": "x"}}]}
# write runs without a confirmation (the permission policy default is "ask"
# for every tool, which would otherwise stop the turn on a confirm panel).
NO_CONFIRM = {"tool_approvals": {"write": False},
              "tool_permissions": {"default": "allow", "rules": []}}


class Scripted:
    """A model callable returning canned outputs in order, recording what it saw.

    Each call takes the next output from `outputs` (the last one repeats)
    and records the messages it was sent in `seen`. It never blocks: the
    place a test waits is inside the tool (SlowWrite), which is where a
    console user would be typing while a turn is busy.
    """

    def __init__(self, *outputs):
        self.outputs = list(outputs)
        self.seen: list[list[dict]] = []
        self.calls = 0

    async def __call__(self, *, messages, tools, tool_choice=None):
        self.calls += 1
        self.seen.append([dict(m) for m in messages])
        return self.outputs.pop(0) if self.outputs else {"content": "done"}


class SlowWrite:
    """A stand-in for the write tool that waits until the test releases it.

    Installed on the adapter in place of the real write tool: the turn is
    inside a tool call (RUNNING, no confirm pending) while it waits, which
    is exactly when a console message may be injected.
    """

    name = "write"
    description = "slow write for tests"
    requires_approval = False
    session_id = None
    working_dir = None
    call_context = None

    def __init__(self):
        self.gate = asyncio.Event()
        self.started = asyncio.Event()

    def parameters_schema(self):
        return {"type": "object", "properties": {"file_path": {"type": "string"},
                                                 "content": {"type": "string"}}}

    def resolve_path(self, path):
        return path

    async def execute(self, **kwargs):
        self.started.set()
        await self.gate.wait()
        return f"wrote {kwargs.get('file_path')}"

    async def aclose(self):  # the adapter's stop() closes its tools
        return None


def install_slow_write(runner) -> SlowWrite:
    slow = SlowWrite()
    runner._adapter._tools = [slow]
    return slow


async def make_session(db, registry, sid, model, *, config=None, max_steps=None):
    import app.adapters.cagent_adapter as adapter_module

    from app.core.session_runtime import build_runner
    from app.models.domain import AgentTemplate, AgentType

    original = adapter_module._make_model
    adapter_module._make_model = lambda client, name: model
    try:
        cfg = {"engine": "cagent", "vision": True, **NO_CONFIRM}
        if max_steps is not None:
            cfg["max_steps"] = max_steps
        cfg.update(config or {})
        agent = await db.create_agent(AgentTemplate(
            name=f"inject-{sid}", description="", agent_type=AgentType.TOOL_USE,
            system_prompt="You are a test agent.", tool_names=["write"],
            config=cfg, openai_model="test-model"))
        session = await db.create_session(agent.id, working_dir=str(ROOT / f"wd-{sid}"),
                                          session_id=sid)
        runner = await build_runner(session, agent, db, registry)
    finally:
        adapter_module._make_model = original
    (ROOT / f"wd-{sid}").mkdir(parents=True, exist_ok=True)
    return session, runner


async def wait_until(predicate, timeout=10.0, interval=0.02):
    """Wait for predicate() to be true; it may return an awaitable."""
    async def truthy() -> bool:
        value = predicate()
        if asyncio.iscoroutine(value):
            value = await value
        return bool(value)

    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if await truthy():
            return True
        await asyncio.sleep(interval)
    return await truthy()


async def has_tool_row(db, session_id) -> bool:
    return any(m.role == "tool" for m in await db.get_messages(session_id))


def user_texts(messages: list[dict]) -> list[str]:
    """The text of each user message; an image-carrying one (content is a
    list of parts) contributes its text parts joined."""
    out: list[str] = []
    for m in messages:
        if m["role"] != "user":
            continue
        content = m["content"]
        if isinstance(content, list):
            out.append("".join(p.get("text", "") for p in content if p.get("type") == "text"))
        else:
            out.append(content)
    return out


def user_rows(db_messages) -> list:
    return [m for m in db_messages if m.role == "user"]


def attach() -> str:
    """A saved attachment reference for one real 1x1 PNG, through the store."""
    from app.core import attachments

    return attachments.save_attachment(_PNG_2X2).ref


# A valid 2x2 RGB PNG (the attachment store decodes images to validate them).
_PNG_2X2 = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000002000000020802000000fdd49a730000001249444154789c633cc1c5c5c0c0c0c40006000b3800e03193e22f0000000049454e44ae426082")


async def in_tool_step(runner, slow) -> None:
    """Submit a tool call and wait until the tool is running (the injection
    window): the model returned TOOL_CALL and the executor is inside it."""
    await runner.submit("first turn")
    await wait_until(slow.started.is_set)


def settled(runner) -> bool:
    return runner._turn_task is None and runner._inbox.empty()


@asynccontextmanager
async def collecting_user_frames(runner):
    """Subscribe to the runner for the duration of the block; yields a list
    that receives every USER frame broadcast meanwhile."""
    frames: list = []
    async with runner.subscribe() as events:
        async def pump() -> None:
            async for ev in events:
                if ev.type == "user":
                    frames.append(ev)
        task = asyncio.ensure_future(pump())
        try:
            yield frames
        finally:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, StopAsyncIteration):
                pass


# ------------------------------------------------------------ runner layer


async def test_two_injections_during_tool_step():
    section("two injections between a tool step and the next model call")
    from app.adapters.registry import AdapterRegistry
    from app.db.mock import MockMemoryDatabase
    from app.models.domain import SessionStatus

    db = MockMemoryDatabase()
    registry = AdapterRegistry()
    model = Scripted(TOOL_CALL, {"content": "final"})
    session, runner = await make_session(db, registry, "i-two", model)
    registry.register(session.id, runner)
    await runner.start()
    slow = install_slow_write(runner)
    await in_tool_step(runner, slow)

    ref = attach()
    ok1 = await runner.inject("inject one", client_id="c1")
    ok2 = await runner.inject("inject two", images=[{"ref": ref}], client_id="c2")
    check(ok1 and ok2, "both injections are accepted between the tool step and the next call")
    check(runner.queued_turns == 2, f"queued_turns counts the two pending injections: {runner.queued_turns}")

    slow.gate.set()
    await wait_until(lambda: settled(runner))

    step2 = model.seen[1]
    texts = user_texts(step2)
    check("inject one" in texts and "inject two" in texts,
          f"the second model call sees both injected messages: {texts}")
    check(texts.index("first turn") < texts.index("inject one") < texts.index("inject two"),
          "they come after the turn's own input, in the order sent")

    rows = await db.get_messages(session.id)
    injected_rows = [m for m in user_rows(rows) if m.content in ("inject one", "inject two")]
    check(len(injected_rows) == 2, f"each injection is its own user row: {[m.content for m in injected_rows]}")
    check(injected_rows[0].id != injected_rows[1].id, "the two rows have distinct ids")
    img_row = next(m for m in injected_rows if m.content == "inject two")
    check((img_row.metadata or {}).get("images") == [{"ref": ref}],
          f"the image is stored as a reference on its row: {img_row.metadata}")
    check(all(m.from_session_id is None for m in injected_rows),
          "injected rows have no from_session_id (the console user sent them)")
    check(runner.pending_injections == 0, "nothing is pending once delivered")
    check((await db.get_session(session.id)).status == SessionStatus.WAITING_USER,
          "the session is idle after the turn")
    await runner.stop()


async def test_pending_messages_untouched():
    """An approval note still goes through ctx.pending_messages, one per step."""
    section("approval note keeps using pending_messages")
    from app.adapters.registry import AdapterRegistry
    from app.db.mock import MockMemoryDatabase

    db = MockMemoryDatabase()
    registry = AdapterRegistry()
    model = Scripted(TOOL_CALL, {"content": "after note"}, {"content": "final"})
    session, runner = await make_session(db, registry, "i-note", model,
                                         config={"tool_approvals": {"write": True},
                                                 "tool_permissions": {"default": "ask", "rules": []}})
    registry.register(session.id, runner)
    await runner.start()
    await runner.submit("first")
    await wait_until(lambda: runner._pending_confirms)
    call_id = next(iter(runner._pending_confirms))
    check(not await runner.inject("while waiting"), "a console message is not injected during WAITING_CONFIRM")
    await runner.resolve_decision(call_id, True, "note for the model")
    await wait_until(lambda: model.calls == 2)
    step2 = user_texts(model.seen[1])
    check("note for the model" in step2, f"the note reaches the model through pending_messages: {step2}")
    check("while waiting" not in step2, "the console message waited as the next turn")
    await wait_until(lambda: settled(runner))
    await runner.stop()


async def test_plain_completion_moves_to_next_turn():
    section("plain-text completion: the injection becomes the next turn")
    from app.adapters.registry import AdapterRegistry
    from app.db.mock import MockMemoryDatabase
    from app.models.domain import SessionStatus

    db = MockMemoryDatabase()
    registry = AdapterRegistry()
    # max_steps=1 with a text-only step: pre_run_step for the (only) step
    # runs first, then the model returns text and the turn ends. Inject
    # while the model call is in flight (after pre_run_step): accepted, but
    # nothing can deliver it in this turn, so it runs as the next turn.
    held = asyncio.Event()

    class Held(Scripted):
        async def __call__(self, *, messages, tools, tool_choice=None):
            if self.calls == 0:
                await held.wait()
            return await super().__call__(messages=messages, tools=tools, tool_choice=tool_choice)

    model = Held({"content": "wrapping up"}, {"content": "second"})
    session, runner = await make_session(db, registry, "i-plain", model, max_steps=1)
    registry.register(session.id, runner)
    await runner.start()
    async with collecting_user_frames(runner) as seen_user:
        await runner.submit("first")
        await wait_until(lambda: runner._turn_task is not None)
        await asyncio.sleep(0.05)
        check(await runner.inject("too late for this turn", client_id="late-1"),
              "accepted while the turn is running")
        held.set()
        await wait_until(lambda: settled(runner))
    rows = user_rows(await db.get_messages(session.id))
    contents = [m.content for m in rows]
    check("too late for this turn" in contents, f"the message is in the history: {contents}")
    check(contents.index("first") < contents.index("too late for this turn"),
          "it was saved after the first turn's input")
    check(model.calls == 2, f"it ran as its own turn (two model calls): {model.calls}")
    check("too late for this turn" in user_texts(model.seen[1]),
          "the second turn's model call saw it")
    check((await db.get_session(session.id)).status == SessionStatus.WAITING_USER,
          "the session is idle afterwards")
    late_frame = next((e for e in seen_user
                       if e.type == "user" and e.data == "too late for this turn"), None)
    check(late_frame is not None and late_frame.client_id == "late-1"
          and bool(late_frame.message_id),
          f"the re-queued turn's USER frame carries the client_id and the saved id: "
          f"{late_frame and (late_frame.client_id, late_frame.message_id)}")
    first_frame = next((e for e in seen_user if e.type == "user" and e.data == "first"), None)
    check(first_frame is not None and first_frame.client_id is None,
          "a turn submitted without client_id keeps its USER frame untagged")
    await runner.stop()


async def test_last_step_not_injected():
    section("the last step of a turn does not take injections")
    from app.adapters.registry import AdapterRegistry
    from app.db.mock import MockMemoryDatabase

    db = MockMemoryDatabase()
    registry = AdapterRegistry()
    # max_steps=1: the first step is the last one. pre_run_step must not
    # deliver into it, or should_continue would end the turn with the
    # message still in ctx (lost).
    model = Scripted(TOOL_CALL, {"content": "two"})
    session, runner = await make_session(db, registry, "i-last", model, max_steps=1)
    registry.register(session.id, runner)
    await runner.start()
    slow = install_slow_write(runner)
    await in_tool_step(runner, slow)
    check(await runner.inject("on the last step"), "accepted while the turn runs")
    slow.gate.set()
    await wait_until(lambda: settled(runner))
    contents = [m.content for m in user_rows(await db.get_messages(session.id))]
    check("on the last step" in contents, f"the message is not lost: {contents}")
    check("on the last step" not in user_texts(model.seen[0]),
          "it was not pushed into the last step")
    check("on the last step" in user_texts(model.seen[1]), "it ran as the next turn")
    await runner.stop()


# ------------------------------------------------------------- stop paths


async def test_cancel_turn_requeues_before_inbox():
    section("cancel_turn: injections run first in the next turn, ahead of queued turns")
    from app.adapters.registry import AdapterRegistry
    from app.db.mock import MockMemoryDatabase

    db = MockMemoryDatabase()
    registry = AdapterRegistry()
    model = Scripted(TOOL_CALL, {"content": "x"}, {"content": "y"})
    session, runner = await make_session(db, registry, "i-cancel", model)
    registry.register(session.id, runner)
    await runner.start()
    slow = install_slow_write(runner)
    await in_tool_step(runner, slow)
    # The tool is still running, so the injection cannot be delivered yet.
    check(await runner.inject("held injection", client_id="held"), "accepted")
    await runner.submit("queued behind")
    check(runner.queued_turns == 2, f"both are counted: {runner.queued_turns}")
    await runner.cancel_turn()
    slow.gate.set()
    await wait_until(lambda: settled(runner))
    user_seq = [m.content for m in user_rows(await db.get_messages(session.id))
                if m.content in ("held injection", "queued behind")]
    check(user_seq == ["held injection", "queued behind"],
          f"the injection ran before the queued turn: {user_seq}")
    await runner.stop()


async def test_interrupt_persists_before_turn_end():
    section("POST /interrupt: injections are saved before the cancelled turn_end")
    from app.adapters.registry import AdapterRegistry
    from app.db.mock import MockMemoryDatabase
    from app.models.domain import MessageRole, SessionStatus

    db = MockMemoryDatabase()
    registry = AdapterRegistry()
    model = Scripted(TOOL_CALL, {"content": "x"})
    session, runner = await make_session(db, registry, "i-int", model)
    registry.register(session.id, runner)
    await runner.start()
    slow = install_slow_write(runner)
    await in_tool_step(runner, slow)
    check(await runner.inject("persist me", client_id="p1"), "accepted")
    await runner.submit("dropped turn")
    seen_user: list = []
    async with runner.subscribe() as events:
        result = await runner.interrupt()
        try:
            while True:
                ev = await asyncio.wait_for(events.__anext__(), timeout=5)
                if ev.type == "user":
                    seen_user.append(ev)
        except (asyncio.TimeoutError, StopAsyncIteration):
            pass
    check(result["cancelled"] and result["dropped"] == 1,
          f"the running turn is cancelled and the queued turn dropped: {result}")
    check(result["status"] == "WAITING_USER", f"the session ends idle: {result}")
    slow.gate.set()
    await wait_until(lambda: settled(runner))
    rows = await db.get_messages(session.id)
    inj = next((i for i, m in enumerate(rows)
                if m.role == MessageRole.USER and m.content == "persist me"), None)
    ends = [i for i, m in enumerate(rows) if m.role == MessageRole.MARK
            and '"turn_end"' in m.content and "cancelled" in m.content]
    check(inj is not None, "the injection was saved")
    check(bool(ends) and inj < ends[0], f"it precedes the cancelled turn_end: inj={inj} turn_end={ends}")
    check(not any(m.role == MessageRole.USER and m.content == "dropped turn" for m in rows),
          "the queued turn was dropped, not saved")
    check((await db.get_session(session.id)).status == SessionStatus.WAITING_USER,
          "the stored status is WAITING_USER")
    check(any(e.client_id == "p1" and e.message_id == rows[inj].id for e in seen_user),
          f"a USER frame carried client_id and the saved id: {[(e.client_id, e.message_id) for e in seen_user]}")
    await runner.stop()


# ------------------------------------------------------------- http / ws


def asgi_client():
    import app.main  # noqa: F401 — registers the routes
    from app.main import app

    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                             base_url="http://test")


async def test_http_modes():
    section("POST /messages: mode auto / inject / queue and from_session_id")
    from app.adapters.registry import get_registry
    from app.db.deps import get_db

    db, registry = get_db(), get_registry()
    model = Scripted(TOOL_CALL, {"content": "final"})
    queued_user: list = []
    session, runner = await make_session(db, registry, "h-modes", model)
    registry.register(session.id, runner)
    await runner.start()
    slow = install_slow_write(runner)
    await in_tool_step(runner, slow)

    async with asgi_client() as client:
        r = await client.post(f"/api/v1/sessions/{session.id}/messages",
                              json={"content": "auto console", "client_id": "c-auto"})
        check(r.status_code == 202 and r.json()["status"] == "injected",
              f"auto without from_session_id is injected into the running turn: {r.text}")
        check(r.json()["client_id"] == "c-auto" and r.json()["queued_turns"] >= 1,
              f"the receipt echoes client_id and counts pending work: {r.json()}")
        r = await client.post(f"/api/v1/sessions/{session.id}/messages",
                              json={"content": "from session", "from_session_id": "other"})
        check(r.json()["status"] == "queued", f"a cross-session message is always queued: {r.text}")
        r = await client.post(f"/api/v1/sessions/{session.id}/messages",
                              json={"content": "forced queue", "mode": "queue", "client_id": "q-1"})
        check(r.json()["status"] == "queued" and r.json()["client_id"] == "q-1",
              f"mode=queue is queued and echoes client_id: {r.text}")
        r = await client.post(f"/api/v1/sessions/{session.id}/messages",
                              json={"content": "explicit inject", "mode": "inject", "client_id": "c-inj"})
        check(r.json()["status"] == "injected", f"mode=inject is injected while possible: {r.text}")
        g = await client.get(f"/api/v1/sessions/{session.id}")
        check(g.status_code == 200 and g.json().get("queued_turns", 0) >= 1,
              f"GET /sessions/{{id}} reports queued_turns: {g.json().get('queued_turns')}")
    async with collecting_user_frames(runner) as queued_user:
        slow.gate.set()
        await wait_until(lambda: settled(runner))
    tagged = next((e for e in queued_user if e.type == "user" and e.data == "forced queue"), None)
    check(tagged is not None and tagged.client_id == "q-1" and bool(tagged.message_id),
          f"the queued turn's USER frame carries its client_id: "
          f"{tagged and (tagged.client_id, tagged.message_id)}")
    await runner.stop()


def test_ws_receipt_and_user_frame():
    """Through the real WS route, on the app's own loop (TestClient portal):
    the receipt frame and the USER frame with client_id / message_id."""
    section("WS stream: receipt frame and USER frame with client_id")
    from fastapi.testclient import TestClient

    import app.main  # noqa: F401 — registers the routes
    from app.main import app
    from app.adapters.registry import get_registry
    from app.db.deps import get_db

    model = Scripted(TOOL_CALL, {"content": "final"})
    with TestClient(app) as c:
        db, registry = get_db(), get_registry()
        session, runner = c.portal.call(lambda: make_session(db, registry, "ws", model))
        registry.register(session.id, runner)
        c.portal.call(runner.start)
        slow = install_slow_write(runner)
        c.portal.call(lambda: in_tool_step(runner, slow))

        with c.websocket_connect(f"/api/v1/sessions/{session.id}/stream") as ws:
            state = json.loads(ws.receive_text())
            check(state["type"] == "session_state" and "queued_turns" in state["data"],
                  f"session_state carries queued_turns: {state['data'].get('queued_turns')}")
            ws.send_text(json.dumps({"content": "ws inject", "client_id": "ws1"}))
            receipt = json.loads(ws.receive_text())
            check(receipt["type"] == "status", f"the receipt is a status frame: {receipt}")
            payload = json.loads(receipt["data"])
            check(payload.get("injection", {}).get("status") == "injected"
                  and payload["injection"].get("client_id") == "ws1",
                  f"it says injected with the client_id: {payload}")
            slow.gate.set()
            user_frame = None
            for _ in range(50):
                frame = json.loads(ws.receive_text())
                if frame["type"] == "user" and frame.get("client_id") == "ws1":
                    user_frame = frame
                    break
            check(user_frame is not None and bool(user_frame.get("message_id")),
                  f"a USER frame carries client_id and message_id: "
                  f"{user_frame and {k: user_frame.get(k) for k in ('type', 'client_id', 'message_id')}}")
        c.portal.call(runner.stop)


def main() -> int:
    asyncio.run(test_two_injections_during_tool_step())
    asyncio.run(test_pending_messages_untouched())
    asyncio.run(test_plain_completion_moves_to_next_turn())
    asyncio.run(test_last_step_not_injected())
    asyncio.run(test_cancel_turn_requeues_before_inbox())
    asyncio.run(test_interrupt_persists_before_turn_end())
    asyncio.run(test_http_modes())
    test_ws_receipt_and_user_frame()
    if FAILURES:
        print(f"\n{len(FAILURES)} failure(s):")
        for item in FAILURES:
            print(f"  - {item}")
        return 1
    print("\nall checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
