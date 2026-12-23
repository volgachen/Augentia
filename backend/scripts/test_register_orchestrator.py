"""Offline checks for plugins/steward/register_orchestrator.py.

Hermetic: _common.use_isolated_state() points the database and
AUGENTIA_HOME at a throwaway temp dir; the steward plugin is loaded from
the repo into the registry the same way the host does it.

Covers:
  - every tool the template names is a registered tool (built-in or
    steward's), so a renamed tool fails here and not in a session
  - first run creates the template: prompt equals orchestrator_prompt.md
    byte for byte, 17 tools, compression_token_threshold 600000,
    plugins.steward.enabled true, the five approval settings, the two
    permission rules
  - second run updates in place: one row, same id, --model takes effect,
    the prompt follows a change to the file; a new prompt is a new version
  - --name and --id select the template to create or update

Run from backend/:  python scripts/test_register_orchestrator.py
"""
from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
from pathlib import Path

import _common  # noqa: F401 — sys.path + .env
from _common import fail, ok, section

ROOT = _common.use_isolated_state("augentia-regorch-")

import app.adapters.tools  # noqa: E402,F401 — registers built-in tools
from app.adapters.tools.registry import list_available, register_plugin_tools  # noqa: E402
from app.db.sqlite import SqliteDatabase  # noqa: E402
from app.plugins.loader import import_plugin  # noqa: E402
from app.plugins.manifest import read_manifest  # noqa: E402
from app.plugins.tools import tool_entries  # noqa: E402

BACKEND = Path(__file__).resolve().parents[1]
FAILURES: list[str] = []


def check(condition: bool, label: str) -> None:
    if condition:
        ok(label)
    else:
        fail(label)
        FAILURES.append(label)


def load_register():
    spec = importlib.util.spec_from_file_location(
        "register_orchestrator", BACKEND / "plugins" / "steward" / "register_orchestrator.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def register_steward_tools() -> None:
    path = BACKEND / "plugins" / "steward"
    imported = import_plugin(read_manifest(path), path)
    register_plugin_tools("steward", tool_entries(None, "steward", imported.capabilities.tools, "Steward"))


def agents() -> list:
    db = SqliteDatabase(os.environ["SQLITE_PATH"])
    try:
        return asyncio.run(db.list_agents())
    finally:
        asyncio.run(db.close())


def main() -> int:
    register_steward_tools()
    ro = load_register()

    section("tool names")
    available = set(list_available())
    missing = [t for t in ro.TOOL_NAMES if t not in available]
    check(not missing, f"all {len(ro.TOOL_NAMES)} tools are registered (missing: {missing})")
    check(len(ro.TOOL_NAMES) == 17 and len(set(ro.TOOL_NAMES)) == 17, "17 distinct tools")
    check(set(ro.TOOL_APPROVALS) == {"subagent", "session_send", "steward__send_message",
                                     "steward__stop_session", "steward__close_session"},
          "the five approval settings are the agreed ones")
    check(all(v is False for v in ro.TOOL_APPROVALS.values()), "and all five are False")

    section("first run creates the template")
    agent, created = asyncio.run(ro.register())
    check(created, "reported as created")
    prompt = ro.PROMPT_FILE.read_text(encoding="utf-8")
    check(agent.system_prompt == prompt, "system_prompt equals orchestrator_prompt.md byte for byte")
    check(len(agent.tool_names) == 17 and set(agent.tool_names) == set(ro.TOOL_NAMES),
          "tool_names complete")
    cfg = agent.config
    check(cfg.get("compression_token_threshold") == 600000, "compression_token_threshold 600000")
    check(cfg.get("plugins", {}).get("steward", {}).get("enabled") is True, "plugins.steward.enabled true")
    check(cfg.get("vision") is True, "vision true")
    check(cfg.get("tool_approvals") == ro.TOOL_APPROVALS, "tool_approvals has the five settings, all False")
    rules = cfg.get("tool_permissions", {}).get("rules", [])
    check(cfg.get("tool_permissions", {}).get("default") == "allow", "tool_permissions.default allow")
    check(len(rules) == 2 and {r["effect"] for r in rules} == {"deny"}, "two deny rules")
    check(any(r.get("paths") and "./.env" in r["paths"] for r in rules), "one denies sensitive files")
    check(any(r.get("commands") == ["rm -rf *", "rm -rf /*"] for r in rules), "one denies rm -rf")
    check(agent.agent_type.value == "tool_use", "agent_type tool_use")
    check(agent.openai_model == "claude-opus-5-5", "default model")

    section("second run updates in place")
    agent2, created2 = asyncio.run(ro.register(model="gpt-test"))
    check(not created2, "reported as updated")
    check(agent2.id == agent.id, "same id")
    check(agent2.openai_model == "gpt-test", "--model takes effect")
    rows = [a for a in agents() if a.name == "Orchestrator"]
    check(len(rows) == 1, f"exactly one Orchestrator row (got {len(rows)})")

    # The prompt follows the file; a changed prompt is stored as a new version.
    original = ro.PROMPT_FILE.read_text(encoding="utf-8")
    try:
        ro.PROMPT_FILE.write_text(original + "\n\none more line\n", encoding="utf-8")
        agent3, _ = asyncio.run(ro.register())
        check(agent3.id == agent.id, "still the same id after a prompt change")
        check(agent3.system_prompt.rstrip().endswith("one more line"), "prompt follows the file")
        db = SqliteDatabase(os.environ["SQLITE_PATH"])
        try:
            version = asyncio.run(db.get_system_prompt(agent3.system_prompt_id))
            check(version.previous_id == agent.system_prompt_id, "the new prompt chains to the previous version")
        finally:
            asyncio.run(db.close())
    finally:
        ro.PROMPT_FILE.write_text(original, encoding="utf-8")

    section("--name and --id")
    other, created_other = asyncio.run(ro.register(name="Second Orchestrator"))
    check(created_other and other.name == "Second Orchestrator" and other.id != agent.id,
          "--name creates a separate template")
    by_id, _ = asyncio.run(ro.register(agent_id=agent.id, model="claude-opus-5-5"))
    check(by_id.id == agent.id and by_id.openai_model == "claude-opus-5-5", "--id updates that template")
    named = [a for a in agents() if a.name == "Orchestrator"]
    check(len(named) == 1 and named[0].openai_model == "claude-opus-5-5",
          "still one Orchestrator, model restored through --id")

    if FAILURES:
        print(f"\n{len(FAILURES)} failure(s):")
        for item in FAILURES:
            print(f"  - {item}")
        return 1
    print("\nall checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
