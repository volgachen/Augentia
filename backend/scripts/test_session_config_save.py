"""Session config save: null keys, merged validation, rollback, 400.

A Config-tab save writes explicit nulls for every field the user left empty.
Those nulls must mean "not set", exactly like an absent key: the adapter
reads them with a default, not with cfg.get(key, default) (which returns the
null). And a save must never leave a broken config on disk: the merged
config a live adapter would run on is validated before anything is written,
and if hot-applying fails the file is put back byte for byte and the caller
gets a 400 listing why.

Covers:
  - a config full of explicit nulls starts and hot-reloads
  - a merged config the agent makes invalid is refused with 400, disk untouched
  - reload_config raising ValueError: 400 with the reason, file rolled back
    (including plugin secrets, which must not be replaced by their masks)
  - a sound save lands on disk, hot-reloads and returns the masked config

Run from backend/:  python scripts/test_session_config_save.py
"""
import json
import sys

import _common  # noqa: F401 — sys.path + .env

from _common import fail, ok, section, use_isolated_state

ROOT = use_isolated_state("augentia-config-save-")

import app.adapters.cagent_adapter as cagent_module  # noqa: E402
from app.core.session_config import session_config_path  # noqa: E402
from app.models.domain import AgentTemplate, AgentType  # noqa: E402

failures = 0


def check(cond: bool, msg: str) -> None:
    global failures
    if cond:
        ok(msg)
    else:
        failures += 1
        fail(msg)


async def main() -> int:
    from app.adapters.cagent_adapter import CAgentAdapter
    from app.adapters.registry import AdapterRegistry
    from app.core.session_runtime import build_runner
    from app.db.mock import MockMemoryDatabase
    from app.models.domain import SessionStatus

    db = MockMemoryDatabase()
    registry = AdapterRegistry()
    original_make_model = cagent_module._make_model

    async def model(*, messages, tools, tool_choice=None):
        return {"content": "ok"}

    cagent_module._make_model = lambda client, name: model
    try:
        agent = await db.create_agent(AgentTemplate(
            name="cfg", description="", agent_type=AgentType.TOOL_USE,
            system_prompt="You are a test agent.", tool_names=[],
            config={"tool_image_mode": "user_message", "compression_turn_threshold": 5},
            openai_model="test-model"))
        session = await db.create_session(agent.id, working_dir=str(ROOT / "wd"), session_id="s")

        section("a config full of explicit nulls still starts")
        nulls = {
            "version": 1,
            "tool_image_mode": None, "image_detail": None, "tool_image_limit": None,
            "vision": None, "tool_approvals": None, "max_steps": None,
            "compression_token_threshold": None, "compression_turn_threshold": None,
            "summary_token_threshold": None, "summary_tiers": None,
            "turn_compression_tool_call_threshold": None,
            "turn_compression_instruction": None, "turn_compression_marker": None,
            "compression_instruction": None, "compression_model": None,
            "compression_send_tools": None, "compression_api_format": None,
            "model_params": None, "compression_model_params": None,
            "step_reminder_at": None, "step_reminder": None,
            "tool_limit_at": None, "tool_limit_message": None,
        }
        from app.core.session_config import write_session_config
        write_session_config("s", nulls)
        try:
            runner = await build_runner(session, agent, db, registry)
            adapter = runner._adapter
            check(adapter._tool_image_mode == "inline",
                  f"tool_image_mode null -> 'inline' ({adapter._tool_image_mode!r})")
            check(adapter._tool_image_limit is None,
                  f"tool_image_limit null stays None ({adapter._tool_image_limit!r})")
            check(adapter._approval_overrides == {},
                  f"tool_approvals null -> no overrides ({adapter._approval_overrides!r})")
            check(adapter._agent_cls.MAX_STEPS is None,
                  f"max_steps null -> no step limit ({adapter._agent_cls.MAX_STEPS!r})")
            # The agent's compression_turn_threshold still applies: a key the
            # session does not set comes from the agent (null counts as set).
            check(adapter._agent_cls.COMPRESSION_TURN_THRESHOLD is None,
                  "an explicit null wins over the agent's value")
        except Exception as e:
            check(False, f"start() with null keys raised {type(e).__name__}: {e}")
            return 1

        section("the same null config hot-reloads")
        try:
            await runner.reload_config(dict(nulls))
            check(adapter._tool_image_mode == "inline", "reload_config kept 'inline'")
        except Exception as e:
            check(False, f"reload_config with null keys raised {type(e).__name__}: {e}")

        section("a sound save lands on disk, hot-reloads and comes back masked")
        from app.routers.sessions import _save_session_config
        from app.plugins.host import get_plugin_host

        good = dict(nulls)
        good["compression_turn_threshold"] = 3
        good["tool_image_mode"] = "user_message"
        returned = await _save_session_config("s", good, good, registry, get_plugin_host(), agent)
        on_disk = json.loads(session_config_path("s").read_text(encoding="utf-8"))
        check(on_disk.get("compression_turn_threshold") == 3, "the edit is on disk")
        check(on_disk.get("tool_image_mode") == "user_message", "the image mode is on disk")
        check(adapter._agent_cls.COMPRESSION_TURN_THRESHOLD == 3,
              f"the live adapter picked it up ({adapter._agent_cls.COMPRESSION_TURN_THRESHOLD!r})")
        check(isinstance(returned, dict), "the masked config is returned")

        section("a merged config the agent makes invalid is refused, disk untouched")
        # The session leaves compression_turn_threshold unset and the agent's
        # value is bad: the merged config is invalid even though the session's
        # own config passes.
        bad_agent = await db.create_agent(AgentTemplate(
            name="bad", description="", agent_type=AgentType.TOOL_USE,
            system_prompt="p", tool_names=[],
            config={"image_detail": "huge"}, openai_model="test-model"))
        await db.create_session(bad_agent.id, working_dir=str(ROOT / "wd2"), session_id="s2")
        write_session_config("s2", {"version": 1, "max_steps": 4})
        before = session_config_path("s2").read_bytes()
        from fastapi import HTTPException
        try:
            await _save_session_config("s2", {"version": 1, "max_steps": 4}, {"version": 1},
                                       registry, get_plugin_host(), bad_agent)
            check(False, "a merged config with a bad agent value was accepted")
        except HTTPException as e:
            check(e.status_code == 400, f"merged-config problem -> 400 ({e.status_code})")
            detail = e.detail if isinstance(e.detail, dict) else {}
            check(detail.get("message") == "invalid session config", "the 400 says invalid session config")
            check(any("image_detail" in str(x) for x in detail.get("errors") or []),
                  f"the agent's bad key is named ({detail.get('errors')})")
        check(session_config_path("s2").read_bytes() == before, "the file was not touched")

        section("reload_config raising ValueError: 400 and the file rolled back")
        write_session_config("s3", {"version": 1, "compression_turn_threshold": 2,
                                    "plugins": {"demo": {"config": {"token": "real-secret"}}}})
        await db.create_session(agent.id, working_dir=str(ROOT / "wd3"), session_id="s3")
        s3_runner = await build_runner(await db.get_session("s3"), agent, db, registry)
        original_reload = s3_runner._adapter.reload_config

        async def failing_reload(config):
            raise ValueError("config.tool_image_mode must be 'inline' or 'user_message'")

        s3_runner._adapter.reload_config = failing_reload
        path = session_config_path("s3")
        before = path.read_bytes()
        new = {"version": 1, "compression_turn_threshold": 9,
               "plugins": {"demo": {"config": {"token": "real-secret"}}}}
        try:
            await _save_session_config("s3", new, new, registry, get_plugin_host(), agent)
            check(False, "a save whose reload fails was accepted")
        except HTTPException as e:
            check(e.status_code == 400, f"reload failure -> 400, not 500 ({e.status_code})")
            detail = e.detail if isinstance(e.detail, dict) else {}
            check(any("tool_image_mode" in str(x) for x in detail.get("errors") or []),
                  f"the reason is in detail.errors ({detail.get('errors')})")
        after = path.read_bytes()
        check(after == before, "the file is byte-for-byte what it was")
        restored = json.loads(after.decode("utf-8"))
        check(restored.get("compression_turn_threshold") == 2, "the old value is back")
        check(restored.get("plugins", {}).get("demo", {}).get("config", {}).get("token")
              == "real-secret", "the plugin secret was not replaced by a mask")
        s3_runner._adapter.reload_config = original_reload

        section("a save that creates the file rolls back to no file")
        path4 = session_config_path("s4")
        await db.create_session(agent.id, working_dir=str(ROOT / "wd4"), session_id="s4")
        s4_runner = await build_runner(await db.get_session("s4"), agent, db, registry)
        s4_runner._adapter.reload_config = failing_reload
        # build_runner seeds a config.json; remove it so the save is the one
        # that creates the file.
        path4.unlink()
        try:
            await _save_session_config("s4", {"version": 1}, {"version": 1},
                                       registry, get_plugin_host(), agent)
        except HTTPException:
            pass
        check(not path4.exists(), "the newly written file was removed again")
    finally:
        cagent_module._make_model = original_make_model
        for sid in list(getattr(registry, "_runners", {})):
            await registry.remove(sid)
    if failures:
        print(f"\n{failures} CHECK(S) FAILED")
        return 1
    print("\nALL SESSION CONFIG SAVE CHECKS PASSED")
    return 0


if __name__ == "__main__":
    import asyncio
    sys.exit(asyncio.run(main()))
