"""Offline checks for config.tool_approvals reaching the adapter, and for a
Config-tab save keeping what the session inherits from its agent template.

Fully isolated: AUGENTIA_HOME in a temp dir, mock database, one throwaway
plugin under the temp home, no model calls — no network, never touches
backend/.env's real database.
Covers:
  - build_adapter merges the agent's tool_approvals into the adapter config
    (template {"session_send": False, "read": False}, session unset), and
    after start() _requires_approval["session_send"] is False
  - tool_approvals is replaced as a whole key, never merged per tool: the
    template's {"session_send": False, "read": False} under a session
    {"read": True} ends up as {"read": True} only, and session_send is back
    to its tool default (asking)
  - neither side sets it -> the adapter has no approval overrides
  - reload regression: template max_steps=16 over a session config.json
    without max_steps, saved through the real PUT /sessions/{id}/config route,
    leaves the live adapter's _config["max_steps"] at 16 (before: None, i.e.
    no step limit); the template's tool_approvals survive the save too
  - the same through PUT /sessions/{id}/plugins/{plugin_id}
  - the saved file on disk stays the session's own config (nothing copied in)

Run from backend/:  python scripts/test_tool_approvals_plumbing.py
"""
import asyncio
import json
import os
import sys
import time
from pathlib import Path

import _common  # noqa: F401 — sys.path + .env

ROOT = _common.use_isolated_state("augentia-approvals-")
HOME = ROOT / "home"
# use_isolated_state points the DB at a temp SQLite file; this script also
# seeds the database from the main thread while TestClient's lifespan owns the
# connection in its own thread, which sqlite refuses. The mock database is
# what init_db() makes with DB_TYPE=mock, and the routes use that one.
os.environ["DB_TYPE"] = "mock"

from _common import fail, info, ok, section  # noqa: E402

from app.core.session_runtime import RUNTIME_CONFIG_KEYS, build_adapter, merged_runtime_config  # noqa: E402
from app.models.domain import AgentTemplate, AgentType, Session  # noqa: E402

FAILURES: list[str] = []

AGENT_ID = "agent-approvals"
# The template's approvals: session_send off, read off.
TEMPLATE_APPROVALS = {"session_send": False, "read": False}


def check(condition: bool, label: str) -> None:
    if condition:
        ok(label)
    else:
        fail(label)
        FAILURES.append(label)


def make_agent(config: dict) -> AgentTemplate:
    return AgentTemplate(id=AGENT_ID, name="approvals", description="",
                         agent_type=AgentType.TOOL_USE, system_prompt="test",
                         tool_names=["read", "session_send"], config=config,
                         openai_model="test-model")


def build(session_id: str, agent: AgentTemplate, session_config: dict | None):
    """An adapter built the way the real path builds one (build_adapter).

    `session_config` is what the session's config.json holds; None leaves it
    at what a new session gets (default_session_config).
    """
    from app.core.session_config import write_session_config
    if session_config is not None:
        write_session_config(session_id, session_config)
    return build_adapter(Session(id=session_id, agent_id=agent.id,
                                 working_dir=str(ROOT / "wd")), agent)


async def start(adapter) -> None:
    """Bring the adapter up as a running session would (tools resolved, so
    _requires_approval is populated). No model is ever called."""
    adapter._model_callable = _no_model
    adapter._base_url = "http://127.0.0.1:9"
    adapter._api_key = "unused"
    await adapter.start("test")
    await adapter.stop()


async def _no_model(*, messages, tools, tool_choice=None):  # pragma: no cover — never called
    raise AssertionError("the model must not be called")


# ------------------------------------------------------------ build_adapter

def test_build() -> None:
    section("build_adapter: the agent's tool_approvals reach the adapter")

    check("tool_approvals" in RUNTIME_CONFIG_KEYS, "tool_approvals is one of RUNTIME_CONFIG_KEYS")
    check(len(RUNTIME_CONFIG_KEYS) == len(set(RUNTIME_CONFIG_KEYS)), "RUNTIME_CONFIG_KEYS has no duplicate")

    # The reported bug: a template with tool_approvals, a session without.
    adapter = build("s-template-only", make_agent({"tool_approvals": TEMPLATE_APPROVALS}), None)
    check(adapter._approval_overrides == TEMPLATE_APPROVALS,
          f"template-only approvals reach the adapter (got {adapter._approval_overrides!r})")
    check(sorted(adapter._config) == ["tool_approvals", "tool_permissions", "version"],
          f"the adapter config is the session config plus tool_approvals (got {sorted(adapter._config)})")

    # Session sets tool_approvals: it replaces the template's as a whole.
    adapter = build("s-session-overrides", make_agent({"tool_approvals": TEMPLATE_APPROVALS}),
                    {"tool_approvals": {"read": True}})
    check(adapter._approval_overrides == {"read": True},
          f"the session's tool_approvals replaces the template's whole map (got {adapter._approval_overrides!r})")
    check("session_send" not in adapter._approval_overrides,
          "session_send is not carried over from the template (whole-key override)")

    # Neither side sets it.
    adapter = build("s-none", make_agent({}), None)
    check(adapter._approval_overrides == {},
          f"no tool_approvals anywhere -> no overrides (got {adapter._approval_overrides!r})")

    # The helper both paths share gives the same answer for the same inputs.
    merged = merged_runtime_config({"version": 1}, make_agent({"tool_approvals": TEMPLATE_APPROVALS}))
    check(merged == {"version": 1, "tool_approvals": TEMPLATE_APPROVALS},
          f"merged_runtime_config fills in the agent's approvals (got {merged!r})")
    merged = merged_runtime_config({"tool_approvals": {"read": True}},
                                   make_agent({"tool_approvals": TEMPLATE_APPROVALS}))
    check(merged == {"tool_approvals": {"read": True}},
          f"merged_runtime_config keeps the session's whole map (got {merged!r})")


async def test_build_started() -> None:
    section("build_adapter: _requires_approval after start()")

    # _requires_approval is built in start() from the overrides. It is the map
    # gate_tool_call consults, so it is what "the setting is in effect" means.
    agent = make_agent({"tool_approvals": TEMPLATE_APPROVALS})
    adapter = build("s-started", agent, None)
    await start(adapter)
    check(adapter._requires_approval.get("session_send") is False,
          f"session_send needs no approval (got {adapter._requires_approval.get('session_send')!r})")
    check(adapter._requires_approval.get("read") is False,
          f"read needs no approval (got {adapter._requires_approval.get('read')!r})")

    # Session {"read": True} over the template: read asks again, and
    # session_send is back to its class default (now False), not the
    # template's value — the whole map is replaced, never merged per tool.
    adapter = build("s-started-override", agent, {"tool_approvals": {"read": True}})
    await start(adapter)
    check(adapter._requires_approval.get("read") is True,
          f"the session's read=True wins over the template (got {adapter._requires_approval.get('read')!r})")
    check("session_send" not in adapter._approval_overrides,
          "session_send is not carried over from the template (whole-key override)")
    check(adapter._requires_approval.get("session_send") is False,
          f"session_send follows its class default once the session replaces the map "
          f"(got {adapter._requires_approval.get('session_send')!r})")


# ------------------------------------------------------------------- reload

# A throwaway plugin so PUT /sessions/{id}/plugins/{plugin_id} has something
# to switch. Minimal Plugin subclass; no hooks, no tools, so nothing it does
# touches the adapter's config.
_PLUGIN_DIR = HOME / "plugins" / "switcher"
_PLUGIN_DIR.mkdir(parents=True, exist_ok=True)
(_PLUGIN_DIR / "plugin.json").write_text(json.dumps({
    "id": "switcher", "name": "Switcher", "version": "1.0.0", "api_version": 1,
    "entry": "plugin:P", "description": "switch only",
    # A session schema (even an empty one) is what makes the plugin listed
    # per session, so PUT /sessions/{id}/plugins/switcher can switch it.
    "config": {"session": {"type": "object", "properties": {}, "additionalProperties": False}},
}), encoding="utf-8")
(_PLUGIN_DIR / "plugin.py").write_text(
    "from app.plugins.sdk import Plugin\nclass P(Plugin):\n    pass\n", encoding="utf-8")


def stored(session_id: str) -> dict:
    path = HOME / "sessions" / session_id / "config.json"
    return json.loads(path.read_text(encoding="utf-8"))


def live_adapter(session_id: str):
    from app.adapters.registry import get_registry
    return get_registry().get(session_id)._adapter


def test_reload_http() -> None:
    """Two live sessions with a template max_steps=16 and template approvals,
    each saved through one of the two routes that call _save_session_config."""
    section("reload: PUT /sessions/{id}/config keeps what the session inherits from the agent")

    from fastapi.testclient import TestClient
    from app.main import app
    from app.db import deps

    async def prepare(db, session_id: str) -> Session:
        await db.create_agent(make_agent({"tool_approvals": TEMPLATE_APPROVALS, "max_steps": 16}))
        return await db.create_session(AGENT_ID, working_dir=str(ROOT / "wd"), session_id=session_id)

    async def live(db, session_id: str) -> None:
        """A runner the way get_or_rehydrate builds it: its adapter runs on the
        merged config (template max_steps 16, template approvals)."""
        from app.adapters.registry import get_registry
        from app.core.session_runtime import build_runner
        agent = await db.get_agent(AGENT_ID)
        session = await db.get_session(session_id)
        runner = await build_runner(session, agent, db, get_registry())
        runner._adapter._model_callable = _no_model

    async def prepare_all(db) -> None:
        for sid in ("s-reload-config", "s-reload-plugin"):
            await prepare(db, sid)
        for sid in ("s-reload-config", "s-reload-plugin"):
            await live(db, sid)

    with TestClient(app) as client:
        # The app is up (lifespan ran init_db, DB_TYPE=mock -> a fresh
        # MockMemoryDatabase). Seed that one, the instance the routes use.
        db = deps.get_db()
        asyncio.run(prepare_all(db))

        adapter = live_adapter("s-reload-config")
        check(adapter._config.get("max_steps") == 16, "before the save: the live adapter has the template's max_steps=16")
        check(adapter._approval_overrides == TEMPLATE_APPROVALS, "before the save: the template's approvals are in effect")

        # What the Config tab sends back: the config GET returned, with one
        # unrelated key edited. GET returns the session's own config, which has
        # no max_steps (it inherits the template's).
        current = client.get("/api/v1/sessions/s-reload-config/config").json()
        check("max_steps" not in current, "GET /config is the session's own config: no max_steps in it")
        edited = dict(current)
        edited["turn_compression_instruction"] = "总结这一轮"
        r = client.put("/api/v1/sessions/s-reload-config/config", json={"config": edited})
        check(r.status_code == 200, f"PUT /config saved ({r.status_code}: {r.text[:200]})")

        check("max_steps" not in stored("s-reload-config"),
              "config.json on disk stays the session's own (no max_steps copied in)")
        check(adapter._config.get("max_steps") == 16,
              f"after reload the live adapter still has the template's max_steps=16 "
              f"(got {adapter._config.get('max_steps')!r})")
        check(adapter._agent_cls.MAX_STEPS == 16,
              f"the rebuilt agent class keeps MAX_STEPS 16 (got {adapter._agent_cls.MAX_STEPS!r})")
        check(adapter._approval_overrides == TEMPLATE_APPROVALS,
              f"after reload the template's tool_approvals are still in effect (got {adapter._approval_overrides!r})")
        check(adapter._requires_approval.get("session_send") is False,
              "after reload session_send still needs no approval")
        check(adapter._config.get("turn_compression_instruction") == "总结这一轮",
              "the session's own edit arrived with the same save")

        # The session sets tool_approvals itself: whole-key override, after reload too.
        edited["tool_approvals"] = {"read": True}
        r = client.put("/api/v1/sessions/s-reload-config/config", json={"config": edited})
        check(r.status_code == 200, f"PUT /config with the session's tool_approvals saved ({r.status_code})")
        check(adapter._approval_overrides == {"read": True},
              f"after reload the session's tool_approvals replace the template's (got {adapter._approval_overrides!r})")
        check(adapter._requires_approval.get("session_send") is False,
              "session_send follows its class default once the session sets tool_approvals")

        # Dropping the key again: the template's are back (still no stale copy on disk).
        del edited["tool_approvals"]
        r = client.put("/api/v1/sessions/s-reload-config/config", json={"config": edited})
        check(r.status_code == 200, f"PUT /config without tool_approvals saved ({r.status_code})")
        check(adapter._approval_overrides == TEMPLATE_APPROVALS,
              f"template approvals are back once the session stops setting the key (got {adapter._approval_overrides!r})")

        section("reload: PUT /sessions/{id}/plugins/{plugin_id} keeps the inherited keys too")
        adapter = live_adapter("s-reload-plugin")
        check(adapter._config.get("max_steps") == 16, "before the save: the live adapter has the template's max_steps=16")
        r = client.put("/api/v1/sessions/s-reload-plugin/plugins/switcher", json={"enabled": True})
        check(r.status_code == 200, f"PUT /plugins/switcher saved ({r.status_code}: {r.text[:200]})")
        check(stored("s-reload-plugin").get("plugins", {}).get("switcher") == {"enabled": True},
              "the plugin switch is on disk")
        check(adapter._config.get("max_steps") == 16,
              f"after the plugin save the live adapter still has the template's max_steps=16 "
              f"(got {adapter._config.get('max_steps')!r})")
        check(adapter._approval_overrides == TEMPLATE_APPROVALS,
              f"after the plugin save the template's tool_approvals are still in effect (got {adapter._approval_overrides!r})")


if __name__ == "__main__":
    started = time.time()
    test_build()
    asyncio.run(test_build_started())
    test_reload_http()
    info(f"ran in {time.time() - started:.1f}s")
    if FAILURES:
        print(f"\n{len(FAILURES)} CHECK(S) FAILED")
        sys.exit(1)
    print("\nALL TOOL-APPROVALS PLUMBING CHECKS PASSED")
