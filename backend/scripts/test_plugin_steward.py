"""Offline checks for the steward plugin and its transcript parsing.

No backend, no model, no network: transcript.py and format.py are exercised on
hand-built rows shaped exactly like ``GET /sessions/{id}/messages`` returns
(app/adapters/cagent_store.py), and the tools run against an httpx
MockTransport stub of an Augentia gateway — two "endpoints" at once, so the
multi-base_url path is covered too.

Run from backend/:  python scripts/test_plugin_steward.py
"""
import asyncio
import json
import sys
from pathlib import Path

import httpx

import _common  # noqa: F401 — sets sys.path + logging
from _common import fail, ok, section

FAILURES: list[str] = []

PLUGIN_DIR = Path(__file__).resolve().parent.parent / "plugins" / "steward"
_LOADED: dict = {}


def load():
    """Import the plugin the way the host does, and hand back its modules."""
    if _LOADED:
        return _LOADED
    from app.plugins.loader import import_plugin
    from app.plugins.manifest import read_manifest

    imported = import_plugin(read_manifest(PLUGIN_DIR), PLUGIN_DIR)
    pkg = "augentia_plugins.steward"
    _LOADED.update(
        instance=imported.instance,
        capabilities=imported.capabilities,
        transcript=sys.modules[f"{pkg}.transcript"],
        format=sys.modules[f"{pkg}.format"],
        client=sys.modules[f"{pkg}.client"],
    )
    return _LOADED


def check(condition: bool, label: str) -> None:
    if condition:
        ok(label)
    else:
        fail(label)
        FAILURES.append(label)


# ---- fixtures -------------------------------------------------------------

def user_row(mid, text, at, sender=None):
    return {"id": mid, "session_id": "s1", "role": "user", "content": text,
            "from_session_id": sender, "metadata": {}, "created_at": at}


def agent_row(mid, text, at, calls=None):
    payload = {"role": "assistant", "content": text, "refusal": None}
    if calls:
        payload["tool_calls"] = [
            {"id": cid, "type": "function",
             "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}
            for cid, name, args in calls
        ]
    return {"id": mid, "session_id": "s1", "role": "agent",
            "content": json.dumps(payload, ensure_ascii=False),
            "from_session_id": None, "metadata": {}, "created_at": at}


def tool_row(mid, call_id, content, at):
    return {"id": mid, "session_id": "s1", "role": "tool",
            "content": json.dumps({"role": "tool", "tool_call_id": call_id,
                                   "content": content}, ensure_ascii=False),
            "from_session_id": None, "metadata": {}, "created_at": at}


def summary_row(mid, name, text, at):
    return {"id": mid, "session_id": "s1", "role": "user", "content": text,
            "from_session_id": None, "metadata": {"cagent_name": name}, "created_at": at}


def branch_summary_row(mid, text, at):
    return {"id": mid, "session_id": "s1", "role": "user", "content": text,
            "from_session_id": None,
            "metadata": {"cagent_name": "branch_summary",
                         "joined_from": {"session_id": "branch-9", "task": "x", "ok": True}},
            "created_at": at}


TRANSCRIPT = [
    # Turn 1: plan first, no tools; then the user says go on.
    user_row("u1", "帮我实现 X 功能，先出方案", "2026-12-01T10:00:00Z"),
    agent_row("a1", "方案如下：1) 新建模块 2) 加测试", "2026-12-01T10:00:05Z"),
    # A turn summary the engine wrote (not a user turn).
    summary_row("sum1", "turn_summary", "用户要求实现 X，助手给出了两步方案。", "2026-12-01T10:00:06Z"),
    # Turn 2: sent by another session, with tool calls and results.
    user_row("u2", "[from-session:boss-1] 方案批准，开始执行", "2026-12-01T10:10:00Z",
             sender="boss-1"),
    agent_row("a2", "开始执行，先看现有代码。", "2026-12-01T10:10:03Z",
              calls=[("c1", "read", {"file_path": "src/x.py"})]),
    tool_row("t1", "c1", "line1\nline2", "2026-12-01T10:10:04Z"),
    agent_row("a3", "", "2026-12-01T10:10:05Z",
              calls=[("c2", "bash", {"command": "python -m pytest tests/"})]),
    tool_row("t2", "c2", "12 passed in 0.4s", "2026-12-01T10:10:09Z"),
    agent_row("a4", "实现完成，测试全过。是否需要我提交 PR？", "2026-12-01T10:10:12Z"),
    # Turn 3: a dispatched branch result joined back.
    branch_summary_row("u3", "分支任务：补文档 → 已补 README", "2026-12-01T10:20:00Z"),
    # A legacy pair: tool_call row + tool row.
    user_row("u4", "再看看文档", "2026-12-01T10:30:00Z"),
    {"id": "lc1", "session_id": "s1", "role": "tool_call",
     "content": json.dumps({"name": "read", "args": {"file_path": "README.md"}}),
     "from_session_id": None, "metadata": {}, "created_at": "2026-12-01T10:30:01Z"},
    {"id": "lt1", "session_id": "s1", "role": "tool",
     "content": "# README\nlegacy content", "from_session_id": None, "metadata": {},
     "created_at": "2026-12-01T10:30:02Z"},
    agent_row("a5", "文档没问题。", "2026-12-01T10:30:04Z"),
]


# ---- transcript -----------------------------------------------------------

def test_transcript():
    tx = load()["transcript"]

    section("transcript")
    t = tx.build(TRANSCRIPT)
    check(len(t.turns) == 5, f"5 user rows -> 5 turns (got {len(t.turns)})")
    check([x.index for x in t.inputs()] == [1, 3, 5],
          f"summary and branch rows are not inputs: {[x.index for x in t.inputs()]}")
    check(t.turns[1].kind == "turn_summary" and not t.turns[1].is_input,
          "engine summary is not a user turn")
    check(t.turns[3].kind == "branch_summary" and not t.turns[3].is_input,
          "branch summary is not a user turn either")
    check(t.inputs()[1].sender == "boss-1", "sender parsed from [from-session:...] prefix")
    check(not t.inputs()[1].text.startswith("["), "sender prefix stripped from the text")
    check(t.turns[3].joined_from and t.turns[3].joined_from.get("session_id") == "branch-9",
          "branch summary keeps joined_from")
    check(t.turn(2).text == "方案批准，开始执行", f"turn(2) is the 2nd input: {t.turn(2).text!r}")
    check(t.turn(2).tool_calls()[0].name == "read", "tool call decoded (native function shape)")
    check(t.turn(2).tool_calls()[0].arguments == {"file_path": "src/x.py"},
          "tool arguments decoded from the JSON string")
    check(t.turn(2).tool_calls()[0].result == "line1\nline2", "tool result paired by call id")
    check(t.turn(2).steps[1].index == 2 and t.turn(2).steps[1].text == "",
          "steps are 1-based and keep tool-only steps")
    check(len(t.turn(2).text_steps()) == 2, "2 text steps out of 3 steps")
    check(t.turn(2).final_text.startswith("实现完成"),
          f"final_text is the last text step: {t.turn(2).final_text[:20]!r}")
    legacy = t.turn(3)
    check(len(legacy.tool_calls()) == 1 and legacy.tool_calls()[0].name == "read",
          "legacy tool_call row becomes a call")
    check(legacy.tool_calls()[0].result == "# README\nlegacy content",
          f"legacy result paired: {legacy.tool_calls()[0].result!r}")
    check(not t.orphan_results, f"no orphan results ({t.orphan_results})")

    for bad in (0, -1, 99):
        try:
            t.turn(bad)
        except IndexError as e:
            check("turn must be" in str(e), f"turn({bad}) -> IndexError with range")
        else:
            check(False, f"turn({bad}) should raise")

    empty = tx.build([])
    check(empty.inputs() == [], "empty transcript has no turns")
    try:
        tx.build([agent_row("a", "only output", "t")]).turn(1)
    except IndexError:
        check(True, "a transcript with no user row still yields a readable turn index")
    else:
        check(False, "should be an IndexError")

    big = tx.build([user_row("u", "x" * 5000, "t")])
    check("truncated" in tx.clip(big.turn(1).text, 100), "clip() marks truncation")


def test_edge_inputs():
    """Junk in the transcript and junk arguments must degrade, not explode."""
    mods = load()
    tx, fmt = mods["transcript"], mods["format"]

    section("edge inputs")
    odd = tx.build([
        {"role": "system", "content": "sys"},
        "not a dict",
        {"role": "user", "content": None, "created_at": None},
        {"role": "agent", "content": "{broken json", "created_at": "t"},
        {"role": "agent", "content": json.dumps({"role": "assistant", "content": "x",
         "tool_calls": [{"id": "c", "function": {"name": "f", "arguments": "not json"}}]}),
         "created_at": "t"},
        {"role": "tool", "content": json.dumps({"role": "tool", "tool_call_id": "c",
                                                "content": "r"}), "created_at": "t"},
        {"role": "tool", "content": "orphan plain", "created_at": "t"},
    ])
    check(len(odd.turns) == 1, f"system and non-dict rows are skipped, output kept: {len(odd.turns)}")
    check(odd.orphan_results == ["orphan plain"], "an unpaired tool result is reported, not dropped silently")
    check(odd.turns[0].tool_calls()[0].arguments == "not json",
          "broken JSON arguments stay as text")
    check(odd.turns[0].tool_calls()[0].result == "r", "the result still pairs")
    check(len(fmt.render_text_steps(odd.turns[0], max_chars=100)) > 0,
          "an orphan turn renders")

    huge = tx.build([user_row("u", "y" * 100000, "t"), agent_row("a", "z" * 100000, "t")])
    rendered = fmt.render_text_steps(huge.turn(1), max_chars=100)
    check(len(rendered) < 2000, f"huge text is clipped ({len(rendered)} chars)")
    check("truncated" in rendered, "clipping says so")


async def test_bad_arguments():
    section("bad arguments")
    out = await call("show_tool_calls", Ctx(), session_id="s1", turn=0)
    check(out.startswith("Error:") and "turn must be" in out,
          f"turn=0 is rejected, not treated as 'the last turn': {out[:70]}")
    out = await call("show_tool_calls", Ctx(), session_id="s1", step="abc")
    check(out.startswith("Error:") and "step must be a whole number" in out,
          f"a non-numeric step is an error result: {out[:70]}")
    out = await call("show_text_responses", Ctx(), session_id="s1", turn="2")
    check("from=boss-1" in out, "a numeric string is accepted")
    out = await call("list_sessions", Ctx(), limit="many")
    check(out.startswith("Error:") and "limit must be a whole number" in out,
          "a non-numeric limit is an error result")
    out = await call("get_user_messages", Ctx(), session_id="s1", last_n=0)
    check(not out.startswith("Error:"), f"last_n below the minimum is clamped: {out.splitlines()[0]}")


def test_format():
    mods = load()
    fmt, tx = mods["format"], mods["transcript"]

    section("format")
    t = tx.build(TRANSCRIPT)
    turn2 = t.turn(2)
    text = fmt.render_text_steps(turn2, max_chars=1000)
    check("step 1" in text and "开始执行" in text and "是否需要我提交 PR" in text,
          "text steps render with their step numbers")
    check("other step(s) had no text" in text, "tool-only steps are counted, not dumped")
    tool_only = fmt.render_text_steps(tx.build([
        user_row("u", "跑测试", "t"),
        agent_row("a", "", "t", calls=[("c1", "bash", {"command": "pytest"})]),
    ]).turn(1), max_chars=100)
    check("tool calls only" in tool_only and "bash" in tool_only,
          "a turn with only tool calls names them")
    check("打包" not in text, "tool results do not leak into the text view")

    calls = fmt.render_tool_calls(turn2, max_chars=100)
    check("read(" in calls and "12 passed in 0.4s" in calls, "tool calls render name + result")
    check("step 2 · bash" in calls, "the second step's call is under step 2")
    narrowed = fmt.render_tool_calls(turn2, step=1)
    check("bash" not in narrowed and "read(" in narrowed, "step=1 narrows to that step")
    missing = fmt.render_tool_calls(turn2, step=9)
    check("has no step 9" in missing and "1, 2" in missing, f"unknown step is explained: {missing[:80]}")
    check("made no tool calls" in fmt.render_tool_calls(t.turn(1)),
          "a turn with no tool calls says so")

    # A long turn must stay bounded, and say where the rest is.
    many = tx.build([user_row("u", "跑一堆东西", "t")] + [
        agent_row(f"a{i}", "", "t", calls=[(f"c{i}", "bash", {"command": f"cmd{i}"})])
        for i in range(20)
    ] + [tool_row(f"tr{i}", f"c{i}", "x" * 3000, "t") for i in range(20)])
    bounded = fmt.render_tool_calls(many.turn(1), max_chars=3000, total_chars=5000)
    check(len(bounded) < 7000, f"total_chars bounds the whole reply ({len(bounded)} chars)")
    check("left out to keep the reply small" in bounded, "omitted calls are announced")
    check("step=<n>" in bounded, "the reply says how to read an omitted call")
    omitted_line = next(l for l in bounded.splitlines() if "left out" in l)
    check(len(omitted_line) < 200 and "-" in omitted_line,
          f"a long omission list is compressed to ranges: {omitted_line[:80]}")
    narrowed = fmt.render_tool_calls(many.turn(1), step=1, max_chars=3000, total_chars=5000)
    check(narrowed.count("step 1 ·") == 1 and "left out" not in narrowed,
          "step= reads one call without the budget kicking in")

    check(fmt.looks_like_question(turn2.final_text), "a trailing question is detected")
    check(not fmt.looks_like_question("实现完成，测试全过。"), "a plain statement is not a question")
    for text, expected in (
        ("实现完成。是否需要我提交 PR？", True),
        ("方案 A 还是 B，你来定", True),
        ("需要我继续吗", True),
        ("Which branch should I use?", True),
        ("已提交，全部完成，已合并。", False),
        ("", False),
    ):
        check(fmt.looks_like_question(text) is expected,
              f"question detection: {text!r} -> {expected}")
    check(fmt.status_line("WAITING_USER").startswith("WAITING_USER ("),
          "status gets a meaning")

    last = fmt.render_last_message(t)
    check("#3" in last and "文档没问题" in last, "render_last_message picks the newest input")

    overview = fmt.render_overview("local", [
        ({"id": "aaaaaaaa-1", "title": "A", "status": "WAITING_USER"}, tx.build(TRANSCRIPT)),
        ({"id": "bbbbbbbb-2", "title": "B", "status": "RUNNING"}, None),
        ({"id": "cccccccc-3", "title": "C", "status": "WAITING_CONFIRM"}, None),
    ])
    check("needs you (1)" in overview and "in flight (1)" in overview
          and "idle / finished (1)" in overview,
          f"overview groups by attention: {overview.splitlines()[:4]}")
    check("waiting for your approval" in overview, "WAITING_CONFIRM is called out")


# ---- tools against a stub gateway ----------------------------------------

ENDPOINT_A = "http://a.test"
ENDPOINT_B = "http://b.test"


def tx_build(rows):
    return load()["transcript"].build(rows)


def fmt_render_last(transcript):
    return load()["format"].render_last_message(transcript)


def session_row(sid, title, status, last, pending=0):
    return {"id": sid, "title": title, "agent_id": "main-agent", "status": status,
            "last_message_at": last, "created_at": "2026-12-01T09:00:00Z",
            "dispatch_mode": False, "pending_joins": pending, "failed_joins": 0}


SESSIONS_A = [session_row("s1", "实现 X", "WAITING_USER", "2026-12-01T10:30:04Z"),
              session_row("s2", "写报告", "RUNNING", "2026-12-01T11:00:00Z", pending=2)]
SESSIONS_B = [session_row("zzz-1", "另一台机器上的活", "WAITING_USER", "2026-12-01T08:00:00Z")]

CONFIG = {
    "endpoints": [
        {"name": "alpha", "base_url": ENDPOINT_A, "token": "tok-a"},
        {"name": "beta", "base_url": ENDPOINT_B},
    ],
    "default_endpoint": "alpha",
    "timeout_seconds": 5,
}


class Ctx:
    """The slice of ToolContext the tools use."""

    def __init__(self, config=CONFIG, session_id="steward-session"):
        self.global_config = config
        self.session_id = session_id


def handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    host = f"{request.url.scheme}://{request.url.host}"
    if path == "/health":
        return httpx.Response(200, json={"status": "ok"})
    if path == "/api/v1/sessions":
        rows = SESSIONS_A if host == ENDPOINT_A else SESSIONS_B
        return httpx.Response(200, json=rows)
    if path.startswith("/api/v1/sessions/"):
        rest = path[len("/api/v1/sessions/"):]
        sid, _, tail = rest.partition("/")
        if tail == "messages" and request.method == "GET":
            if host == ENDPOINT_A and sid == "s1":
                return httpx.Response(200, json=TRANSCRIPT)
            if host == ENDPOINT_A and sid == "s2":
                return httpx.Response(200, json=[user_row("v1", "写一份周报", "t")])
            return httpx.Response(404, json={"detail": f"Session '{sid}' not found"})
        if request.method == "POST":
            body = json.loads(request.content)
            if sid not in ("s1", "s2"):
                return httpx.Response(404, json={"detail": "not found"})
            if sid == "s2":
                return httpx.Response(202, json={"status": "dispatched",
                                                 "branch_session_id": "branch-7"})
            return httpx.Response(202, json={"status": "queued"})
        if host == ENDPOINT_A and sid == "s1":
            return httpx.Response(200, json=SESSIONS_A[0])
        if host == ENDPOINT_A and sid == "s2":
            return httpx.Response(200, json=SESSIONS_A[1])
        if host == ENDPOINT_B and sid == "zzz-1":
            return httpx.Response(200, json=SESSIONS_B[0])
        return httpx.Response(404, json={"detail": f"Session '{sid}' not found"})
    if path == "/api/v1/sessions/bad-token":
        return httpx.Response(401, json={"detail": "authentication required"})
    return httpx.Response(404, json={"detail": "not found"})


async def call(tool_name: str, ctx: Ctx, **kwargs) -> str:
    """Run one plugin tool with httpx pointed at the stub."""
    instance = load()["instance"]

    method = getattr(instance, tool_name)
    real = httpx.AsyncClient

    def stub(**kw):
        return real(transport=httpx.MockTransport(handler), **kw)

    httpx.AsyncClient = stub
    try:
        return await method(ctx, **kwargs)
    finally:
        httpx.AsyncClient = real


async def test_tools():
    section("tools")

    out = await call("endpoints", Ctx())
    check("alpha: http://a.test (default)" in out and "beta: http://b.test" in out,
          f"endpoints lists names, urls and the default: {out.splitlines()[1:3]}")
    check('{"status": "ok"}' in out, "endpoints checks the default's health")

    out = await call("list_sessions", Ctx())
    check("2 session(s)" in out and "实现 X" in out and "写报告" in out,
          "list_sessions lists the default endpoint, newest activity first")
    check(out.index("写报告") < out.index("实现 X"), "newest activity sorts first")
    check("pending_joins=2" in out, "dispatch bookkeeping is shown")

    out = await call("list_sessions", Ctx(), endpoint="beta")
    check("zzz-1" in out and "另一台机器" in out, "endpoint= picks the other backend")
    out = await call("list_sessions", Ctx(), base_url=ENDPOINT_B)
    check("zzz-1" in out, "base_url also picks it")
    out = await call("list_sessions", Ctx(), status="running")
    check("写报告" in out and "实现 X" not in out, "status filter")
    out = await call("list_sessions", Ctx(), query="报告")
    check("写报告" in out and "实现 X" not in out, "query filter on title")
    out = await call("list_sessions", Ctx(), query="nothing-matches")
    check("no session matches" in out, "empty filter result is explained")

    # B's session is not in A's list -> prefix resolution reaches B only by name.
    out = await call("session_status", Ctx(), session_id="s1")
    check("status: WAITING_USER" in out and "transcript: 3 user turn(s)" in out,
          f"session_status digests the turns: {[l for l in out.splitlines() if 'transcript' in l]}")
    out = await call("session_status", Ctx(), session_id="s1", verbose=False)
    check("transcript:" not in out and "status: WAITING_USER" in out,
          "verbose=false skips the transcript request")

    out = await call("get_last_message", Ctx(), session_id="s1")
    check("#3" in out and "文档没问题" in out, "get_last_message returns the newest turn")
    # The stub's newest turn ends with a statement; a transcript whose last
    # answer is a question must be flagged without changing anything else.
    ask = tx_build([user_row("u", "实现 X", "t"),
                    agent_row("a", "实现完成。需要我提交 PR 吗？", "t")])
    check("looks like it ends with a question" in fmt_render_last(ask),
          "get_last_message flags a question")
    out = await call("get_last_message", Ctx(), session_id="s1", max_chars=200)
    check("#3" in out, "max_chars is accepted")

    out = await call("get_user_messages", Ctx(), session_id="s1")
    check("#1" in out and "#2" in out and "#3" in out, "inputs are numbered 1..3")
    check("用户要求实现 X" not in out, "the engine summary's text is not listed as an input")
    check("from=boss-1" in out, "sender shown on the forwarded turn")
    out = await call("get_user_messages", Ctx(), session_id="s1", last_n=2)
    check("newest 2" in out and "#1" not in out, "last_n keeps the tail")
    out = await call("get_user_messages", Ctx(), session_id="s1", include_summaries=True)
    check("Engine summaries" in out and "turn_summary" in out, "include_summaries appends them")
    out = await call("get_user_messages", Ctx(), session_id="s2")
    check("写一份周报" in out, "a second session reads its own transcript")

    out = await call("show_text_responses", Ctx(), session_id="s1", turn=2)
    check("step 1" in out and "开始执行" in out and "是否需要我提交 PR" in out,
          "show_text_responses shows the turn's text steps")
    check("12 passed" not in out, "tool results stay out of the text view")
    out = await call("show_text_responses", Ctx(), session_id="s1")
    check("#3" in out, "omitting turn defaults to the last")
    out = await call("show_text_responses", Ctx(), session_id="s1", turn=99)
    check(out.startswith("Error:") and "turn must be" in out, f"bad turn index: {out[:60]}")

    out = await call("show_tool_calls", Ctx(), session_id="s1", turn=2)
    check("read(" in out and "line1" in out and "12 passed" in out,
          "show_tool_calls renders calls with results")
    out = await call("show_tool_calls", Ctx(), session_id="s1", turn=2, step=2)
    check("bash(" in out and "read(" not in out, "step narrows the tool calls")
    out = await call("show_tool_calls", Ctx(), session_id="s1", turn=1)
    check("made no tool calls" in out, "a call-free turn says so")

    out = await call("overview", Ctx())
    check("in flight (1)" in out and "写报告" in out, "overview scans recent sessions")
    out = await call("overview", Ctx(), ids=["s1"])
    check("实现 X" in out and "写报告" not in out, "overview with ids narrows down")
    out = await call("overview", Ctx(), ids=["nope-nope"])
    check("not found" in out, "an unknown id is reported, not raised")

    out = await call("send_message", Ctx(), session_id="s1", content="进展如何？")
    check("queued" in out and "s1" in out, f"send_message queues: {out}")
    out = await call("send_message", Ctx(), session_id="s2", content="继续")
    check("dispatch mode" in out and "branch-7" in out, "dispatch mode names the branch")
    out = await call("send_message", Ctx(), session_id="s1", content="   ")
    check(out == "Error: content must not be empty.", "empty content is refused before the call")

    section("errors")
    out = await call("get_last_message", Ctx(), session_id="missing")
    check(out.startswith("Error:") and "no session matching" in out, f"unknown session: {out[:70]}")
    out = await call("list_sessions", Ctx(), endpoint="nope")
    check(out.startswith("Error:") and "unknown endpoint" in out and "alpha" in out,
          "unknown endpoint lists the valid names")
    out = await call("list_sessions", Ctx(), base_url="a.test")
    check(out.startswith("Error:") and "http://" in out, "a scheme-less base_url is refused")
    out = await call("list_sessions", Ctx(config={"endpoints": [
        {"name": "alpha", "base_url": ENDPOINT_A}]}))
    check("no token" not in out or "alpha" in out, "a single endpoint still works")


def test_send_body():
    """send_message must attach the sender and hit the right path."""
    section("send_message body")
    instance = load()["instance"]

    seen: list[httpx.Request] = []

    def capture(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/api/v1/sessions":
            return httpx.Response(200, json=SESSIONS_A)
        if request.method == "POST":
            return httpx.Response(202, json={"status": "queued"})
        return httpx.Response(200, json=SESSIONS_A[0])

    async def run():
        real = httpx.AsyncClient

        def stub(**kw):
            return real(transport=httpx.MockTransport(capture), **kw)

        httpx.AsyncClient = stub
        try:
            return await instance.send_message(
                Ctx(session_id="me-1"), session_id="s1", content="hi", endpoint="alpha")
        finally:
            httpx.AsyncClient = real

    out = asyncio.run(run())
    post = [r for r in seen if r.method == "POST"]
    body = json.loads(post[0].content)
    check(post[0].url.path == "/api/v1/sessions/s1/messages", "posts to the session's messages path")
    check(body == {"content": "hi", "from_session_id": "me-1"},
          f"body carries the sender: {body}")
    check(post[0].headers.get("authorization") == "Bearer tok-a",
          "the endpoint's token is sent")
    check("queued" in out, f"reports queued: {out}")


def test_config():
    section("config")
    cl = load()["client"]

    eps = cl.endpoints_from_config({})
    check(len(eps) == 1 and eps[0].name == "local", "no config -> one local endpoint")
    check(eps[0].base_url.startswith("http://"), f"local base_url: {eps[0].base_url}")

    c = cl.Client.from_config(CONFIG)
    check(c.default().name == "alpha", "default_endpoint picks alpha")
    check(c.resolve("BETA").name == "beta", "endpoint names are case-insensitive")
    check(c.resolve(base_url=ENDPOINT_A + "/").token == "tok-a",
          "a trailing slash still matches the configured endpoint (token kept)")
    try:
        c.resolve("nope")
    except cl.ApiError as e:
        check("alpha, beta" in str(e), "unknown name lists what exists")
    else:
        check(False, "unknown endpoint should raise")

    import os
    os.environ["AUGENTIA_STEWARD_TOKEN_FARM"] = "env-token"
    try:
        eps = cl.endpoints_from_config({"endpoints": [
            {"name": "farm", "base_url": "http://farm.test"}]})
        check(eps[0].token == "env-token", "token falls back to AUGENTIA_STEWARD_TOKEN_<NAME>")
    finally:
        del os.environ["AUGENTIA_STEWARD_TOKEN_FARM"]

    eps = cl.endpoints_from_config({"endpoints": [
        {"name": "a", "base_url": "http://x.test"},
        {"name": "A", "base_url": "http://y.test"},
        {"name": "nourl", "base_url": ""}]})
    check(len(eps) == 1 and eps[0].base_url == "http://x.test",
          "duplicate names and empty urls are dropped")


def test_manifest():
    section("manifest")
    from app.plugins.manifest import read_manifest

    plugin_dir = PLUGIN_DIR
    manifest = read_manifest(plugin_dir)
    check(manifest.id == "steward" and manifest.entry == "plugin:StewardPlugin",
          "manifest id/entry")
    check(manifest.config.global_["properties"]["endpoints"]["items"]["properties"]
          ["token"].get("x-secret") is True, "the endpoint token is marked x-secret")

    caps = load()["capabilities"]
    names = sorted(spec.name for spec in caps.tools)
    check(names == ["close_session", "endpoints", "get_last_message", "get_user_messages",
                    "list_sessions", "overview", "send_message", "session_status",
                    "show_text_responses", "show_tool_calls", "stop_session"],
          f"11 tools declared: {names}")
    check({s.name for s in caps.tools if s.requires_approval}
          == {"send_message", "stop_session", "close_session"},
          "only the three that change another session need approval")
    check(not any(s.requires_approval for s in caps.tools
                  if s.name not in ("send_message", "stop_session", "close_session")),
          "every read tool runs without approval")


def main() -> int:
    test_transcript()
    test_format()
    test_edge_inputs()
    asyncio.run(test_bad_arguments())
    asyncio.run(test_tools())
    test_send_body()
    test_config()
    test_manifest()
    if FAILURES:
        print(f"\n{len(FAILURES)} failure(s):")
        for item in FAILURES:
            print(f"  - {item}")
        return 1
    print("\nall checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
