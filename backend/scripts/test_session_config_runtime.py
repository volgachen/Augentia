"""Session config: precedence over the agent, validation, hot reload.

The session's config.json is the more specific scope. A run-time key set in it
(max_steps, the compression thresholds, turn_compression_instruction, ...)
must win over the same key on the agent template; keys it leaves out still
come from the agent. PUT /sessions/{id}/config validates the whole file (one
400 listing every bad key) and a running session picks the new values up on
its next turn.

Run from backend/:  python scripts/test_session_config_runtime.py
"""
import json
import sys

import _common  # noqa: F401 — sys.path + .env

from _common import fail, ok, section, use_isolated_state

ROOT = use_isolated_state("augentia-session-config-")

from fastapi.testclient import TestClient  # noqa: E402

from app.core.session_config_validation import (  # noqa: E402
    RUNTIME_KEYS,
    SessionConfigError,
    check_session_config,
)
from app.core.session_config import ensure_session_config  # noqa: E402
from app.core.session_runtime import _with_agent_keys  # noqa: E402
from app.models.domain import AgentTemplate, AgentType  # noqa: E402

failures = 0


def check(cond: bool, msg: str) -> None:
    global failures
    if cond:
        ok(msg)
    else:
        failures += 1
        fail(msg)


def raises(fn, msg_fragment: str, label: str) -> None:
    try:
        fn()
    except SessionConfigError as e:
        if msg_fragment in str(e):
            ok(f"{label} rejected: {msg_fragment}")
        else:
            failures += 1
            fail(f"{label}: wrong message {str(e)!r}, wanted {msg_fragment!r}")
    else:
        failures += 1
        fail(f"{label} was accepted")


# ---------------------------------------------------------------- precedence

section("precedence: the session's value wins, the agent fills the gaps")
agent = AgentTemplate(
    name="A", description="", agent_type=AgentType.TOOL_USE, system_prompt="",
    config={"max_steps": 9, "turn_compression_instruction": "agent text",
            "compression_turn_threshold": 4},
)

merged = _with_agent_keys({"max_steps": 3}, agent,
                          ("max_steps", "turn_compression_instruction",
                           "compression_turn_threshold", "compression_instruction"))
check(merged["max_steps"] == 3, "a key the session sets keeps the session value")
check(merged["turn_compression_instruction"] == "agent text",
      "a key the session leaves out comes from the agent")
check(merged["compression_turn_threshold"] == 4, "agent thresholds still apply")
check("compression_instruction" not in merged,
      "a key neither side sets stays absent (engine default)")

merged = _with_agent_keys({"turn_compression_instruction": "session text"}, agent,
                          ("turn_compression_instruction",))
check(merged["turn_compression_instruction"] == "session text",
      "a session instruction overrides the agent's")

explicit_null = _with_agent_keys({"max_steps": None}, agent, ("max_steps",))
check(explicit_null["max_steps"] is None,
      "an explicit null is a value: it hides the agent's (no step limit)")

# ---------------------------------------------------------------- max_steps: null = unlimited

section("max_steps: null means no step limit (agent template and session config)")

from app.core.session_config import write_session_config  # noqa: E402
from app.core.session_runtime import build_adapter  # noqa: E402
from app.models.domain import Session  # noqa: E402


def make_agent(agent_id: str, config: dict) -> AgentTemplate:
    return AgentTemplate(id=agent_id, name=agent_id, description="",
                         agent_type=AgentType.TOOL_USE, system_prompt="",
                         tool_names=[], config=config, openai_model="test-model")


def max_steps_of(session_id: str, agent: AgentTemplate, session_config: dict | None = None):
    """MAX_STEPS of the class build_adapter makes for this session.

    The session's config.json is what the Config tab edits, so the test writes
    it the way a save does; None leaves it at the default a new session gets.
    """
    if session_config is not None:
        write_session_config(session_id, session_config)
    else:
        ensure_session_config(session_id, agent.config)
    adapter = build_adapter(Session(id=session_id, agent_id=agent.id,
                                    working_dir=str(ROOT / "wd")), agent)
    return adapter._build_agent_cls().MAX_STEPS


# An agent template without max_steps (main-agent, Orchestrator, work-assistant,
# xhs assistant today): the generated class gets None, not the old 50.
check(max_steps_of("s-no-max-steps", make_agent("a-no-max-steps", {})) is None,
      "agent template without max_steps -> MAX_STEPS None")

# A template that sets its own limit keeps it.
check(max_steps_of("s-template-16", make_agent("a-template-16", {"max_steps": 16})) == 16,
      "agent template max_steps=16 -> MAX_STEPS 16")

# The session sets max_steps to null: it overrides the template's 16 with None.
check(max_steps_of("s-null-over-16", make_agent("a-null-over-16", {"max_steps": 16}),
                   {"max_steps": None}) is None,
      "session max_steps=null overrides the template's 16 with None")

# Null means no limit, not "fall back to the agent": the key is what counts.
check(max_steps_of("s-absent-over-16", make_agent("a-absent-over-16", {"max_steps": 16}),
                   {"version": 1}) == 16,
      "a session that leaves max_steps out follows the agent's 16")

# Null passes validation (it is a value the Config tab can save).
check_session_config({"max_steps": None})
ok("session config {\"max_steps\": null} passes validation")

# The Config tab's \"0\" shorthand never reaches the config: 0 is still refused.
raises(lambda: check_session_config({"max_steps": 0}), "max_steps", "max_steps=0")

# The other positive-int keys keep their meaning.
raises(lambda: check_session_config({"step_reminder_at": 0}), "step_reminder_at",
       "step_reminder_at=0")

# ---------------------------------------------------------------- validation

section("validation: every problem at once, nothing else touched")
check_session_config({"version": 1, "tool_permissions": {"default": "ask", "rules": []},
                      "max_steps": 5, "turn_compression_instruction": "x"})
ok("a sound config passes")

check_session_config({"version": 1, "tool_source": "xhs-agent",
                      "xhs_binding": {"mode": "real"}})
ok("keys this module knows nothing about pass through")

check_session_config({"model_params": {}, "compression_model_params": None,
                      "vision": True, "image_detail": "high", "tool_image_mode": "user_message",
                      "tool_image_limit": 0, "compression_send_tools": False,
                      "turn_compression_marker": ""})
ok("nulls and the documented enum values pass")

raises(lambda: check_session_config({"max_steps": 0}), "max_steps", "max_steps=0")
raises(lambda: check_session_config({"max_steps": "5"}), "max_steps", "max_steps as string")
raises(lambda: check_session_config({"max_steps": True}), "max_steps", "max_steps=true")
raises(lambda: check_session_config({"turn_compression_instruction": "  "}),
       "turn_compression_instruction", "blank instruction")
raises(lambda: check_session_config({"turn_compression_tool_call_threshold": 0}),
       "turn_compression_tool_call_threshold", "threshold=0")
raises(lambda: check_session_config({"compression_send_tools": "yes"}),
       "compression_send_tools", "send_tools as string")
raises(lambda: check_session_config({"image_detail": "huge"}), "image_detail", "bad image_detail")
raises(lambda: check_session_config({"tool_image_mode": "path"}), "tool_image_mode", "bad image mode")
raises(lambda: check_session_config({"tool_image_limit": -1}), "tool_image_limit", "negative image limit")
raises(lambda: check_session_config({"compression_api_format": "grpc"}),
       "compression_api_format", "bad api format")
raises(lambda: check_session_config({"model_params": {"model": "x"}}),
       "model_params", "reserved model_params key")
raises(lambda: check_session_config({"tool_approvals": {"bash": "no"}}),
       "tool_approvals", "tool_approvals value not a boolean")
raises(lambda: check_session_config({"tool_permissions": {"default": "maybe"}}),
       "tool_permissions", "bad tool_permissions default")

try:
    check_session_config({"max_steps": 0, "image_detail": "huge", "compression_api_format": "grpc"})
except SessionConfigError as e:
    check(len(e.errors) == 3, f"all three problems reported at once (got {e.errors})")

check(all(k in RUNTIME_KEYS for k in ("max_steps", "turn_compression_instruction")),
      "RUNTIME_KEYS lists the keys the Config tab edits")

# ----------------------------------------------------------------- API + live

section("PUT /sessions/{id}/config")

from app.main import app  # noqa: E402

client = TestClient(app)
agents = client.get("/api/v1/agents").json()
agent_id = agents[0]["id"]

created = client.post("/api/v1/sessions", json={
    "agent_id": agent_id, "working_dir": str(ROOT / "wd"), "title": "config test",
    "create_mode": "use_existing_directory",
})
check(created.status_code in (200, 201), f"session created ({created.status_code})")
session_id = created.json()["id"]

config = client.get(f"/api/v1/sessions/{session_id}/config").json()
config["turn_compression_instruction"] = "总结这一轮"
config["compression_turn_threshold"] = 3
saved = client.put(f"/api/v1/sessions/{session_id}/config", json={"config": config})
check(saved.status_code == 200, f"sound edit saved ({saved.status_code})")
stored = json.loads((ROOT / "home" / "sessions" / session_id / "config.json")
                    .read_text(encoding="utf-8"))
check(stored.get("turn_compression_instruction") == "总结这一轮", "the edit is on disk")

bad = dict(stored)
bad["max_steps"] = 0
bad["image_detail"] = "huge"
rejected = client.put(f"/api/v1/sessions/{session_id}/config", json={"config": bad})
check(rejected.status_code == 400, f"a bad config is refused ({rejected.status_code})")
detail = rejected.json().get("detail") or {}
check(isinstance(detail, dict) and len(detail.get("errors") or []) == 2,
      f"both problems listed (got {detail})")
after = json.loads((ROOT / "home" / "sessions" / session_id / "config.json")
                   .read_text(encoding="utf-8"))
check(after.get("max_steps") is None, "a refused save writes nothing")

# max_steps=null is a valid edit (the Config tab's "0"): saved as null on disk,
# and a session with it still builds — the adapter must not be handed int(None).
as_dict = dict(stored)
as_dict["max_steps"] = None
saved_null = client.put(f"/api/v1/sessions/{session_id}/config", json={"config": as_dict})
check(saved_null.status_code == 200, f"max_steps=null saved ({saved_null.status_code})")
on_disk = json.loads((ROOT / "home" / "sessions" / session_id / "config.json")
                     .read_text(encoding="utf-8"))
check("max_steps" in on_disk and on_disk["max_steps"] is None,
      f"max_steps=null is on disk as null (got {on_disk.get('max_steps', 'absent')!r})")
template = next(a for a in agents if a["id"] == agent_id)
null_agent = AgentTemplate(id=template["id"], name=template["name"], description="",
                           agent_type=AgentType.TOOL_USE, system_prompt="",
                           tool_names=[], config=template.get("config") or {},
                           openai_model="m")
check(build_adapter(Session(id=session_id, agent_id=template["id"],
                            working_dir=str(ROOT / "wd")), null_agent)
      ._build_agent_cls().MAX_STEPS is None,
      "a session saved with max_steps=null builds, with no step limit")

# The live adapter behind this session is not started (no turn was run), so
# check the reload path directly: a fresh adapter, then reload_config.
from app.adapters.cagent_adapter import CAgentAdapter  # noqa: E402

adapter = CAgentAdapter(db=None, tool_names=[], session_id=session_id,
                        model="m", base_url="http://unused", api_key="k",
                        config={"compression_turn_threshold": 3,
                                "turn_compression_instruction": "old"})
adapter._alive = True  # as after start(); nothing else in _build_agent_cls needs the client
cls = adapter._build_agent_cls()
check(cls.COMPRESSION_TURN_THRESHOLD == 3, "thresholds reach the generated agent class")
check(cls.CUSTOM_TURN_COMPRESSION_INSTRUCTION == "old", "instruction reaches the class")
adapter._config = {"compression_turn_threshold": 7, "turn_compression_instruction": "new"}
new_cls = adapter._build_agent_cls()
check(new_cls.COMPRESSION_TURN_THRESHOLD == 7
      and new_cls.CUSTOM_TURN_COMPRESSION_INSTRUCTION == "new",
      "a rebuilt class carries the new values")

import asyncio  # noqa: E402

asyncio.run(adapter.reload_config({"compression_turn_threshold": 11,
                                   "turn_compression_instruction": "newer"}))
check(adapter._agent_cls.COMPRESSION_TURN_THRESHOLD == 11,
      "reload_config rebuilds the class (next turn uses the new threshold)")
check(adapter._agent_cls.CUSTOM_TURN_COMPRESSION_INSTRUCTION == "newer",
      "reload_config picks up the new instruction")

print()
if failures:
    print(f"FAILED: {failures} check(s)")
    sys.exit(1)
print("all checks passed")
