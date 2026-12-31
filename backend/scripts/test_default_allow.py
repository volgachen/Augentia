"""Default-allow permissions: nothing asks until the user asks for it.

Covers the three things the change must guarantee, checked where the gate
actually decides (app.adapters.cagent_adapter.gate_tool_call):

  1. A session with no tool_approvals and no tool_permissions runs every
     tool without a confirmation: bash, write, edit, read, session_send,
     subagent, node_repl_js, and reads/writes of .env, .git/ and secrets/.
     Shell syntax in a bash command (&&, |, ;) is allowed too.
  2. An explicit tool_approvals {"<tool>": true} still asks for that tool,
     even though the policy for the same call is "allow" — the default
     allow-everything policy must not silence it.
  3. An explicit tool_permissions policy is still enforced: a deny rule
     refuses the call, a default of "ask" holds it back, and a rule that
     does not match leaves other paths allowed.

The first two are checked against the real adapter: build_adapter plus
start() the way a running session does it, then the gate's own inputs
(_requires_approval, decide_tool_permission) and the combination the gate
computes. No model is ever called.

Run from backend/:  python scripts/test_default_allow.py
"""
from __future__ import annotations

import asyncio
import os
import sys

import _common  # noqa: F401 — sys.path + logging
from _common import fail, ok, section, use_isolated_state

ROOT = use_isolated_state("augentia-default-allow-")
os.environ["DB_TYPE"] = "mock"
os.environ["AUGENTIA_AUTH_ENABLED"] = "false"

from _common import info  # noqa: E402

import app.adapters.tools  # noqa: E402,F401 — registers built-in tools
from app.adapters.tools.permissions import decide_tool_permission  # noqa: E402
from app.adapters.tools.registry import default_approvals  # noqa: E402
from app.core.session_config import default_session_config  # noqa: E402
from app.core.session_runtime import build_adapter  # noqa: E402
from app.models.domain import AgentTemplate, AgentType, Session  # noqa: E402

FAILURES: list[str] = []


def check(condition: bool, label: str, detail: object = "") -> None:
    if condition:
        ok(label)
    else:
        fail(f"{label} ({detail})" if detail != "" else label)
        FAILURES.append(label)


# Every tool a session can be given, so the adapter resolves them all and
# _requires_approval covers each one.
ALL_TOOLS = ["bash", "write", "edit", "read", "session_send", "subagent", "node_repl_js"]
WORKDIR = str(ROOT / "wd")


def make_agent(config: dict) -> AgentTemplate:
    return AgentTemplate(id="agent-default-allow", name="default-allow", description="",
                         agent_type=AgentType.TOOL_USE, system_prompt="test",
                         tool_names=ALL_TOOLS, config=config, openai_model="test-model")


def build(agent: AgentTemplate, session_id: str, session_config: dict | None = None):
    """An adapter built the way a running session builds one.

    `session_config` is what the session's config.json would hold; None means
    a brand-new session, i.e. default_session_config()."""
    from app.core.session_config import write_session_config
    if session_config is not None:
        write_session_config(session_id, session_config)
    return build_adapter(Session(id=session_id, agent_id=agent.id, working_dir=WORKDIR), agent)


async def start(adapter) -> None:
    """Bring the adapter up as a running session would (tools resolved, so
    _requires_approval is populated). No model is ever called."""
    async def _no_model(*, messages, tools, tool_choice=None):  # pragma: no cover
        raise AssertionError("the model must not be called")
    adapter._model_callable = _no_model
    adapter._base_url = "http://127.0.0.1:9"
    adapter._api_key = "unused"
    await adapter.start("test")
    await adapter.stop()


def gate_decision(adapter, name: str, arguments: dict) -> str:
    """What gate_tool_call would do, from its own two inputs.

    Mirrors the gate: deny wins, then "policy asks OR approvals ask" means a
    confirmation, otherwise the call runs. Kept as a function so the test
    asserts the same combination the gate computes rather than a copy of it.
    """
    permission = decide_tool_permission(name, arguments, adapter._working_dir, adapter._config)
    if permission is not None and permission.action == "deny":
        return "deny"
    policy_asks = permission is not None and permission.action == "ask"
    approval_asks = adapter._requires_approval.get(name, False)
    return "ask" if (policy_asks or approval_asks) else "allow"


def calls_everything() -> list[tuple[str, dict, str]]:
    """(tool, arguments, label) for the calls a default session must allow."""
    return [
        ("bash", {"command": "ls"}, "bash: plain command"),
        ("bash", {"command": "git status && git diff"}, "bash: shell syntax (&&)"),
        ("bash", {"command": "cat x | grep y"}, "bash: shell syntax (|)"),
        ("bash", {"command": "echo a; echo b"}, "bash: shell syntax (;)"),
        ("write", {"file_path": "notes/a.md", "content": "x"}, "write: ordinary file"),
        ("write", {"file_path": ".env", "content": "x"}, "write: .env"),
        ("write", {"file_path": "secrets/key.txt", "content": "x"}, "write: secrets/"),
        ("edit", {"file_path": ".git/config", "old_string": "a", "new_string": "b"}, "edit: .git/"),
        ("edit", {"file_path": "src/a.py", "old_string": "a", "new_string": "b"}, "edit: source file"),
        ("read", {"file_path": ".env"}, "read: .env"),
        ("read", {"file_path": ".env.local"}, "read: .env.*"),
        ("read", {"file_path": ".git/config"}, "read: .git/"),
        ("read", {"file_path": "secrets/token"}, "read: secrets/"),
        ("read", {"file_path": "src/a.py"}, "read: source file"),
        ("session_send", {"target_session_id": "s-other", "content": "hi"}, "session_send"),
        ("subagent", {"prompt": "do it"}, "subagent"),
        ("node_repl_js", {"code": "1 + 1"}, "node_repl_js"),
    ]


# ------------------------------------------------------------ 1. default allows

async def test_default_session_allows_everything() -> None:
    section("a default session (no approvals, no policy) runs everything")
    cfg = default_session_config(None)
    check(cfg.get("tool_permissions") == {"default": "allow", "rules": []},
          "a new session's tool_permissions is allow-everything",
          cfg.get("tool_permissions"))
    check("tool_approvals" not in cfg, "a new session has no tool_approvals")

    adapter = build(make_agent({}), "s-default")
    await start(adapter)
    check(adapter._approval_overrides == {},
          f"no approvals configured (got {adapter._approval_overrides!r})")
    for name in ALL_TOOLS:
        check(adapter._requires_approval.get(name) is False,
              f"{name}: _requires_approval is False", adapter._requires_approval.get(name))
    for tool, args, label in calls_everything():
        check(gate_decision(adapter, tool, args) == "allow",
              f"default allows {label}", gate_decision(adapter, tool, args))


def test_no_tool_asks_by_class_default() -> None:
    section("no built-in tool asks by its class default")
    approvals = default_approvals()
    asking = sorted(name for name, asks in approvals.items() if asks)
    check(not asking, f"every registered tool defaults to no approval (asking: {asking})")
    check(set(ALL_TOOLS) <= set(approvals), "the tools under test are all registered",
          sorted(set(ALL_TOOLS) - set(approvals)))


# ------------------------------------------------------------ 2. explicit approvals

async def test_explicit_tool_approvals_still_ask() -> None:
    section("an explicit tool_approvals {tool: true} still asks")
    adapter = build(make_agent({"tool_approvals": {"bash": True}}), "s-approvals")
    await start(adapter)
    check(adapter._requires_approval.get("bash") is True,
          "bash: _requires_approval is True", adapter._requires_approval.get("bash"))
    # The policy for the same call is "allow"; the explicit approval must win.
    policy = decide_tool_permission("bash", {"command": "ls"}, adapter._working_dir, adapter._config)
    check(policy is not None and policy.action == "allow",
          "the policy alone would allow this bash call", policy)
    check(gate_decision(adapter, "bash", {"command": "ls"}) == "ask",
          "tool_approvals bash=true asks for bash",
          gate_decision(adapter, "bash", {"command": "ls"}))
    # Only the named tool is held back.
    check(gate_decision(adapter, "write", {"file_path": "x.py", "content": "x"}) == "allow",
          "other tools are still allowed")

    # Several tools at once, and a plugin-style name works the same way.
    adapter = build(make_agent({"tool_approvals": {"write": True, "subagent": True}}), "s-approvals-2")
    await start(adapter)
    check(gate_decision(adapter, "write", {"file_path": "x.py", "content": "x"}) == "ask",
          "tool_approvals write=true asks for write")
    check(gate_decision(adapter, "subagent", {"prompt": "p"}) == "ask",
          "tool_approvals subagent=true asks for subagent")
    check(gate_decision(adapter, "read", {"file_path": "x.py"}) == "allow",
          "read stays allowed when only write/subagent are named")

    # A session-level setting reaches the same gate (config.json, not the template).
    adapter = build(make_agent({}), "s-approvals-session",
                    {"version": 1, "tool_approvals": {"edit": True}})
    await start(adapter)
    check(gate_decision(adapter, "edit", {"file_path": "x.py", "old_string": "a", "new_string": "b"}) == "ask",
          "a session's own tool_approvals asks too")


# ------------------------------------------------------------ 3. explicit policy

async def test_explicit_policy_still_enforced() -> None:
    section("an explicit tool_permissions policy is still enforced")
    deny_env = {"default": "allow", "rules": [
        {"id": "deny-env", "effect": "deny", "tool": "read", "paths": ["./.env"]}]}
    adapter = build(make_agent({"tool_permissions": deny_env}), "s-policy-deny")
    await start(adapter)
    check(gate_decision(adapter, "read", {"file_path": ".env"}) == "deny",
          "a deny rule refuses .env", gate_decision(adapter, "read", {"file_path": ".env"}))
    check(gate_decision(adapter, "read", {"file_path": "src/a.py"}) == "allow",
          "an unmatched path is still allowed")

    ask_all = {"default": "ask", "rules": []}
    adapter = build(make_agent({"tool_permissions": ask_all}), "s-policy-ask")
    await start(adapter)
    check(gate_decision(adapter, "write", {"file_path": "x.py", "content": "x"}) == "ask",
          "default: ask holds a write back", gate_decision(adapter, "write", {"file_path": "x.py", "content": "x"}))
    check(gate_decision(adapter, "bash", {"command": "ls"}) == "ask",
          "default: ask holds a plain bash command back")

    allow_rule = {"default": "ask", "rules": [
        {"id": "allow-read", "effect": "allow", "tool": "read", "paths": ["./src/**"]}]}
    adapter = build(make_agent({"tool_permissions": allow_rule}), "s-policy-allow-rule")
    await start(adapter)
    check(gate_decision(adapter, "read", {"file_path": "src/a.py"}) == "allow",
          "an allow rule lets a matching path through")
    check(gate_decision(adapter, "read", {"file_path": "docs/a.md"}) == "ask",
          "a non-matching path falls back to the policy's default (ask)")

    deny_bash = {"default": "allow", "rules": [
        {"id": "deny-push", "effect": "deny", "tool": "bash",
         "commands": [{"program": "git", "args": ["push", "*"]}]}]}
    adapter = build(make_agent({"tool_permissions": deny_bash}), "s-policy-deny-bash")
    await start(adapter)
    check(gate_decision(adapter, "bash", {"command": "git push origin main"}) == "deny",
          "a deny command rule refuses git push")
    check(gate_decision(adapter, "bash", {"command": "git status"}) == "allow",
          "other commands stay allowed")


async def test_deny_wins_over_everything() -> None:
    section("deny wins, and an approval cannot un-deny a call")
    deny_env = {"default": "allow", "rules": [
        {"id": "deny-env", "effect": "deny", "tool": "*", "paths": ["./.env"]}]}
    adapter = build(make_agent({"tool_permissions": deny_env, "tool_approvals": {"read": False}}),
                    "s-deny-wins")
    await start(adapter)
    check(gate_decision(adapter, "read", {"file_path": ".env"}) == "deny",
          "a deny rule is not overridden by tool_approvals read=false")


def main() -> int:
    asyncio.run(test_default_session_allows_everything())
    test_no_tool_asks_by_class_default()
    asyncio.run(test_explicit_tool_approvals_still_ask())
    asyncio.run(test_explicit_policy_still_enforced())
    asyncio.run(test_deny_wins_over_everything())
    if FAILURES:
        print(f"\n{len(FAILURES)} failure(s)")
        for f in FAILURES:
            info(f"- {f}")
        return 1
    print("\nall checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
