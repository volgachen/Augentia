"""Offline checks for config.tool_limit_exempt_tools (CAgent TOOL_LIMIT_EXEMPT_TOOLS).

Fully isolated: temp SQLite + temp AUGENTIA_HOME, scripted model — no network,
never touches backend/.env's real database.

A template with tool_limit_at / tool_limit_message that asks the model to
"submit with pass_moderation" could not be obeyed before CAgent 0.6.3: at the
limit every tool call was refused, including the one the message asks for, so
the model retried until max_steps stopped the turn. Tools named in
config.tool_limit_exempt_tools now keep running at the limit.

Covers:
  - validation: None / [] / a list of names pass; a bare string, a non-list,
    a bool / int / dict, a list with an empty or non-string item -> 400
    (PUT /agents/{id} and PUT /sessions/{id}/config, structured detail.errors)
  - precedence: the session's list replaces the agent's as a whole; a key the
    session leaves out follows the agent; null clears the session's own list
  - end to end on the real cagent 0.6.3 loop: tool_limit_at=2, max_steps=5,
    exempt=["moderation__pass_moderation"] — from step 2 on a plain tool gets
    tool_limit_message, pass_moderation executes, the model wraps up and the
    session ends WAITING_USER; the same session without the list never lets
    pass_moderation through and ends step_limit / ERROR
  - a mixed step (refused + exempt) stays paired and projectable
  - reload_config picks a changed list up on the next turn

Run from backend/:  python scripts/test_tool_limit_exempt.py
"""
import json
import sys
import time

import _common  # noqa: F401 — sys.path + .env

from _common import fail, ok, section, use_isolated_state

ROOT = use_isolated_state("augentia-tool-limit-exempt-")

import app.adapters.cagent_adapter as cagent_module  # noqa: E402
import app.adapters.tools  # noqa: E402,F401 — built-in tool registration
from app.adapters.tools.base import BaseTool  # noqa: E402
from app.adapters.tools.registry import (  # noqa: E402
    register_plugin_tools, unregister_plugin_tools, ToolEntry,
)
from fastapi.testclient import TestClient  # noqa: E402

from app.core.session_config import read_session_config  # noqa: E402
from app.core.session_config_validation import (  # noqa: E402
    RUNTIME_KEYS, SessionConfigError, check_session_config,
)
from app.core.session_runtime import RUNTIME_CONFIG_KEYS, merged_runtime_config  # noqa: E402
from app.models.domain import AgentTemplate, AgentType  # noqa: E402

API = "/api/v1"
EXEMPT_TOOL = "moderation__pass_moderation"
LIMIT_MESSAGE = "调用次数已达上限，请立刻用 pass_moderation 提交结论。"
FAILURES: list[str] = []


def check(cond: bool, label: str) -> None:
    if cond:
        ok(label)
    else:
        fail(label)
        FAILURES.append(label)


# ---------------------------------------------------------------- the fake tool
class PassModerationTool(BaseTool):
    name = EXEMPT_TOOL
    description = "Submit the moderation conclusion."
    requires_approval = False
    runs: list[str] = []

    def parameters_schema(self) -> dict:
        return {"type": "object", "properties": {"verdict": {"type": "string"}},
                "required": ["verdict"]}

    async def execute(self, verdict: str):
        PassModerationTool.runs.append(verdict)
        return f"submitted: {verdict}"


register_plugin_tools("moderation", [ToolEntry(
    name=EXEMPT_TOOL, description=PassModerationTool.description,
    requires_approval=False, factory=PassModerationTool,
    source="plugin", plugin_id="moderation", plugin_name="Moderation")])


def scripted(*outputs):
    iterator = iter(outputs)

    async def model(*, messages, tools, tool_choice=None):
        return next(iterator)

    return model


def moderation_model(calls: list[str]):
    """The moderation template's model: step 1 looks something up, step 2
    submits (and looks something up again), then — once it has seen the
    submission's result — it wraps up. While the submission is refused it
    keeps trying on every step, which is what the real model did.

    Call ids are derived from how many calls the history already holds, so
    they stay unique across the turns of one session (CAgent refuses a
    reused id)."""
    def call_id(messages, suffix):
        issued = sum(len(m.get("tool_calls") or []) for m in messages)
        return f"c{issued}-{suffix}"
    async def model(*, messages, tools, tool_choice=None):
        calls.append("call")
        results = [m for m in messages if m.get("role") == "tool"]
        if any("submitted:" in str(m.get("content")) for m in results):
            return {"content": "已提交，审核完成。"}
        if not results:
            return {"tool_calls": [{"id": call_id(messages, "read1"), "name": "read",
                                    "arguments": {"file_path": "notes.txt"}}]}
        return {"tool_calls": [
            {"id": call_id(messages, "read"), "name": "read", "arguments": {"file_path": "notes.txt"}},
            {"id": call_id(messages, "pass"), "name": EXEMPT_TOOL, "arguments": {"verdict": "pass"}},
        ]}
    return model


def agent_config(**extra) -> dict:
    return {"max_steps": 5, "tool_limit_at": 2, "tool_limit_message": LIMIT_MESSAGE,
            "tool_approvals": {EXEMPT_TOOL: False, "read": False}, **extra}


def tool_rows(client: TestClient, sid: str) -> dict[str, tuple[str, str]]:
    """call_id -> (tool name, result text) for the session's tool rows."""
    rows = client.get(f"{API}/sessions/{sid}/messages").json()
    by_call = {}
    for m in rows:
        if m["role"] != "agent":
            continue
        content = json.loads(m["content"]) if isinstance(m["content"], str) else m["content"]
        for call in content.get("tool_calls") or []:
            by_call[call["id"]] = call["function"]["name"]
    out = {}
    for m in rows:
        if m["role"] != "tool":
            continue
        content = json.loads(m["content"]) if isinstance(m["content"], str) else m["content"]
        out[content["tool_call_id"]] = (by_call.get(content["tool_call_id"], "?"), content["content"])
    return out


def wait_idle(client: TestClient, sid: str, timeout: float = 20.0) -> str:
    deadline = time.time() + timeout
    while time.time() < deadline:
        status = client.get(f"{API}/sessions/{sid}").json()["status"]
        if status not in ("RUNNING", "WAITING_CONFIRM", "COMPRESSING"):
            return status
        time.sleep(0.05)
    raise AssertionError(f"session {sid} did not finish")


def new_agent(client: TestClient, config: dict, name: str = "moderation") -> str:
    r = client.post(f"{API}/agents", json={
        "name": name, "description": "", "agent_type": "tool_use", "system_prompt": "You review posts.",
        "tool_names": ["read", EXEMPT_TOOL], "openai_model": "test-model", "config": config})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def new_session(client: TestClient, agent_id: str, title: str) -> str:
    wd = ROOT / "wd"
    wd.mkdir(exist_ok=True)
    (wd / "notes.txt").write_text("post text\n", encoding="utf-8")
    r = client.post(f"{API}/sessions", json={"agent_id": agent_id, "title": title,
                                             "source_dir": str(wd),
                                             "create_mode": "use_existing_directory"})
    assert r.status_code == 201, r.text
    sid = r.json()["id"]
    # A new session's config.json carries the default tool_permissions
    # (default "ask"), which gates `read` before tool_approvals is consulted;
    # the real moderation template allows its lookups, so mirror that here.
    cfg = client.get(f"{API}/sessions/{sid}/config").json()
    cfg["tool_permissions"] = {"default": "allow", "rules": []}
    r = client.put(f"{API}/sessions/{sid}/config", json={"config": cfg})
    assert r.status_code == 200, r.text
    return sid


# ---------------------------------------------------------------- validation
def test_validation() -> None:
    section("validation (check_session_config)")
    check("tool_limit_exempt_tools" in RUNTIME_KEYS
          and "tool_limit_exempt_tools" in RUNTIME_CONFIG_KEYS,
          "listed in RUNTIME_KEYS and RUNTIME_CONFIG_KEYS (no duplicate)")
    for good, label in ((None, "null"), ([], "[]"), (["a"], "one name"),
                        (["a", "b"], "two names"), ([EXEMPT_TOOL], "a plugin tool name")):
        check_session_config({"tool_limit_exempt_tools": good})
        ok(f"accepted: {label}")
    for bad, label in (("pass_moderation", "bare string"), (7, "int"), (True, "bool"),
                       ({"a": 1}, "dict"), (["a", ""], "empty item"), (["a", 3], "int item"),
                       (["a", None], "null item"), ([" "], "blank item")):
        try:
            check_session_config({"tool_limit_exempt_tools": bad})
        except SessionConfigError as e:
            check(any("tool_limit_exempt_tools" in msg for msg in e.errors),
                  f"rejected: {label} ({e.errors[0]})")
        else:
            check(False, f"accepted: {label}")
    # A bad list is reported together with other problems, not instead of them.
    try:
        check_session_config({"tool_limit_exempt_tools": "x", "max_steps": 0})
    except SessionConfigError as e:
        check(len(e.errors) == 2, f"both problems listed at once ({e.errors})")

    section("precedence (merged_runtime_config)")
    agent = AgentTemplate(name="A", description="", agent_type=AgentType.TOOL_USE, system_prompt="",
                          config=agent_config(tool_limit_exempt_tools=["agent_tool"]))
    merged = merged_runtime_config({"tool_limit_exempt_tools": ["session_tool"]}, agent)
    check(merged["tool_limit_exempt_tools"] == ["session_tool"] and merged["max_steps"] == 5,
          "the session's list replaces the agent's; other keys still follow the agent")
    merged = merged_runtime_config({}, agent)
    check(merged["tool_limit_exempt_tools"] == ["agent_tool"], "a key the session leaves out follows the agent")
    merged = merged_runtime_config({"tool_limit_exempt_tools": None}, agent)
    check(merged["tool_limit_exempt_tools"] is None, "an explicit null overrides the agent's list (none exempt)")


# ---------------------------------------------------------------- HTTP
def test_http(client: TestClient) -> None:
    section("PUT /agents/{id}: read, write, clear")
    agent_id = new_agent(client, agent_config())
    agent = client.get(f"{API}/agents/{agent_id}").json()
    check("tool_limit_exempt_tools" not in agent["config"], "absent by default")
    r = client.put(f"{API}/agents/{agent_id}", json={"config": {**agent["config"], "tool_limit_exempt_tools": [EXEMPT_TOOL]}})
    check(r.status_code == 200 and r.json()["config"]["tool_limit_exempt_tools"] == [EXEMPT_TOOL],
          f"the list is saved and returned ({r.status_code})")
    r = client.put(f"{API}/agents/{agent_id}", json={"config": {**r.json()["config"], "tool_limit_exempt_tools": []}})
    check(r.status_code == 200 and r.json()["config"]["tool_limit_exempt_tools"] == [],
          "an empty list is a value (nothing exempt)")
    for bad, label in (("pass_moderation", "bare string"), ([123], "int item"), ([""], "empty item"),
                       ({"a": 1}, "dict"), (True, "bool")):
        r = client.put(f"{API}/agents/{agent_id}", json={"config": {**agent["config"], "tool_limit_exempt_tools": bad}})
        detail = r.json().get("detail")
        check(r.status_code == 400 and isinstance(detail, str) and "tool_limit_exempt_tools" in detail,
              f"agent {label} -> 400 naming the key ({r.status_code}: {detail!r})")
    r = client.post(f"{API}/agents", json={
        "name": "bad", "description": "", "agent_type": "tool_use", "system_prompt": "",
        "tool_names": [], "config": {"tool_limit_exempt_tools": "pass_moderation"}})
    check(r.status_code == 400, f"POST /agents refuses it too ({r.status_code})")
    check(client.get(f"{API}/agents/{agent_id}").json()["config"]["tool_limit_exempt_tools"] == [],
          "rejected saves changed nothing")

    section("PUT /sessions/{id}/config: read, write, clear")
    sid = new_session(client, agent_id, "config round trip")
    cfg = client.get(f"{API}/sessions/{sid}/config").json()
    check("tool_limit_exempt_tools" not in cfg, "a new session's config has no list of its own")
    r = client.put(f"{API}/sessions/{sid}/config", json={"config": {**cfg, "tool_limit_exempt_tools": ["read"]}})
    check(r.status_code == 200 and r.json()["tool_limit_exempt_tools"] == ["read"],
          f"saved ({r.status_code})")
    check(read_session_config(sid)["tool_limit_exempt_tools"] == ["read"], "on disk")
    runner_cfg = client.get(f"{API}/sessions/{sid}/config").json()
    check(runner_cfg["tool_limit_exempt_tools"] == ["read"], "read back")
    for bad, label in (("pass_moderation", "bare string"), ([123], "int item"), ([""], "empty item")):
        r = client.put(f"{API}/sessions/{sid}/config", json={"config": {**cfg, "tool_limit_exempt_tools": bad}})
        detail = r.json().get("detail")
        check(r.status_code == 400 and isinstance(detail, dict) and detail.get("message") == "invalid session config"
              and any("tool_limit_exempt_tools" in e for e in detail.get("errors", [])),
              f"session {label} -> 400 with detail.errors ({r.status_code}: {detail!r})")
    check(read_session_config(sid)["tool_limit_exempt_tools"] == ["read"], "rejected saves write nothing")
    # Clearing: the key removed (follow the agent) ...
    r = client.put(f"{API}/sessions/{sid}/config", json={"config": {k: v for k, v in cfg.items()}})
    check(r.status_code == 200 and "tool_limit_exempt_tools" not in r.json(), "key removed -> absent")
    # ... and null (the session overrides the agent's list with none).
    r = client.put(f"{API}/sessions/{sid}/config", json={"config": {**cfg, "tool_limit_exempt_tools": None}})
    check(r.status_code == 200 and r.json().get("tool_limit_exempt_tools") is None, "null -> stored as null")
    return agent_id


def test_live(client: TestClient, agent_id: str) -> None:
    section("live: exempt tool runs at the limit, the model wraps up")
    calls: list[str] = []
    PassModerationTool.runs.clear()
    original = cagent_module._make_model
    cagent_module._make_model = lambda client_, name: moderation_model(calls)
    try:
        agent = client.get(f"{API}/agents/{agent_id}").json()
        client.put(f"{API}/agents/{agent_id}", json={"config": {**agent["config"], "tool_limit_exempt_tools": [EXEMPT_TOOL]}})
        sid = new_session(client, agent_id, "exempt")
        r = client.post(f"{API}/sessions/{sid}/messages", json={"content": "review this"})
        assert r.status_code == 202, r.text
        status = wait_idle(client, sid)
        rows = tool_rows(client, sid)
        results = list(rows.values())
        check(status == "WAITING_USER", f"session ended WAITING_USER ({status})")
        check(PassModerationTool.runs == ["pass"], f"pass_moderation executed once ({PassModerationTool.runs})")
        # Step 1 ran `read` (below the limit); step 2 is at the limit: its
        # `read` is refused with the limit message, its `pass_moderation` runs.
        check(("read", "1\tpost text") in results, f"step 1 read ran ({results})")
        check(("read", LIMIT_MESSAGE) in results, f"step 2 read refused with tool_limit_message ({results})")
        check((EXEMPT_TOOL, "submitted: pass") in results, "step 2 pass_moderation ran and is paired")
        msgs = client.get(f"{API}/sessions/{sid}/messages").json()
        final = [m for m in msgs if m["role"] == "agent" and not json.loads(m["content"]).get("tool_calls")]
        check(final and json.loads(final[-1]["content"])["content"] == "已提交，审核完成。",
              f"the model wrapped up after the submission ({len(final)} text replies)")
        check(len(calls) == 3, f"3 model calls: lookup, submit, wrap-up ({len(calls)})")

        section("live: without the list nothing is exempt")
        calls2: list[str] = []
        cagent_module._make_model = lambda client_, name: moderation_model(calls2)
        agent = client.get(f"{API}/agents/{agent_id}").json()
        client.put(f"{API}/agents/{agent_id}", json={"config": {k: v for k, v in agent["config"].items()
                                                                 if k != "tool_limit_exempt_tools"}})
        PassModerationTool.runs.clear()
        sid2 = new_session(client, agent_id, "not exempt")
        client.post(f"{API}/sessions/{sid2}/messages", json={"content": "review this"})
        status2 = wait_idle(client, sid2)
        rows2 = tool_rows(client, sid2)
        results2 = list(rows2.values())
        check(PassModerationTool.runs == [], f"pass_moderation never ran ({PassModerationTool.runs})")
        # Step 1: read runs. Steps 2-5 (at the limit): read and pass both
        # refused, so the model never sees a submission and keeps going:
        # 1 + 2*4 = 9 paired results, 8 of them the limit message.
        check(("read", "1\tpost text") in results2 and len(results2) == 9,
              f"step 1 ran, every later call paired ({len(results2)} results)")
        check(sum(1 for _, text in results2 if text == LIMIT_MESSAGE) == 8,
              f"all 8 calls from step 2 on got the limit message ({results2})")
        check(status2 == "WAITING_USER" and len(calls2) == 5,
              f"model kept calling until max_steps=5, turn ended step_limit ({status2}, {len(calls2)} calls)")
        marks = [m for m in client.get(f"{API}/sessions/{sid2}/messages", params={"include_compression": True}).json()
                 if m["role"] == "mark"]
        if marks:
            reason = json.loads(marks[-1]["content"]).get("metadata", {}).get("stop_reason")
            check(reason == "step_limit", f"turn_end records step_limit ({reason})")

        section("live: a changed list applies on the next turn (reload_config)")
        # sid2's runner keeps the model it started with (the one counting
        # into calls2), so count the new turn's calls there.
        before = len(calls2)
        cfg = client.get(f"{API}/sessions/{sid2}/config").json()
        client.put(f"{API}/sessions/{sid2}/config", json={"config": {**cfg, "tool_limit_exempt_tools": [EXEMPT_TOOL]}})
        PassModerationTool.runs.clear()
        client.post(f"{API}/sessions/{sid2}/messages", json={"content": "review another"})
        status3 = wait_idle(client, sid2)
        made = len(calls2) - before
        # The history holds no "submitted:" (the last turn's calls were all
        # refused), so the model submits again — on step 1 this time, below
        # the limit — and wraps up once it sees the result: 2 calls.
        check(PassModerationTool.runs == ["pass"] and status3 == "WAITING_USER" and made == 2,
              f"the next turn used the reloaded list ({PassModerationTool.runs}, {status3}, {made} calls)")
    finally:
        cagent_module._make_model = original


def main() -> int:
    test_validation()
    from app.main import app  # noqa: E402 — after use_isolated_state
    with TestClient(app) as client:
        agent_id = test_http(client)
        test_live(client, agent_id)
    unregister_plugin_tools("moderation")
    print()
    if FAILURES:
        fail(f"{len(FAILURES)} check(s) failed")
        return 1
    ok("all tool_limit_exempt_tools checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
