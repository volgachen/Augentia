"""Register the Orchestrator agent template from this plugin's prompt.

Creates the template named "Orchestrator" (or --name) from
orchestrator_prompt.md next to this file, or updates the existing one in
place when a template of that name (or --id) is already there. Running it
twice leaves one template, with the same id.

The template gets the tools the prompt relies on and a config with the
plugin enabled, a 600000 compression threshold, two safety rules, and the
approval settings the user chose for this role (subagent and the steward
write tools run without a prompt).

Reads the same settings as the backend (backend/.env via get_settings());
works for DB_TYPE=sqlite and mysql.

  python backend/plugins/steward/register_orchestrator.py
  python backend/plugins/steward/register_orchestrator.py --model gpt-x
  python backend/plugins/steward/register_orchestrator.py --name "My Orchestrator"
  python backend/plugins/steward/register_orchestrator.py --id my-orchestrator

The script does not start the app or the plugin host; it only writes the
template. Sessions made from it afterwards load the plugin as usual.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

_BACKEND = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_BACKEND))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(_BACKEND / ".env")

from app.config import get_settings  # noqa: E402
from app.models.domain import AgentTemplate, AgentType  # noqa: E402

PROMPT_FILE = Path(__file__).resolve().parent / "orchestrator_prompt.md"

DEFAULT_NAME = "Orchestrator"
DEFAULT_MODEL = "claude-opus-5-5"

# Every tool the prompt names, plus the file/shell tools it is allowed for
# notes and one-glance facts. Checked against the registry in
# test_register_orchestrator.py: a renamed tool fails the test, not a session.
TOOL_NAMES: list[str] = [
    "bash", "read", "write", "edit",
    "session_send", "session_get", "session_last_messages",
    "subagent", "list_subagents",
    "steward__get_user_messages", "steward__send_message", "steward__session_status",
    "steward__show_text_responses", "steward__show_tool_calls",
    "steward__get_last_message", "steward__stop_session", "steward__close_session",
]

# The user's decision for this role: starting a subagent and steering or
# closing sessions are the orchestrator's job, so they run without a prompt.
TOOL_APPROVALS: dict[str, bool] = {
    "subagent": False,
    "session_send": False,
    "steward__send_message": False,
    "steward__stop_session": False,
    "steward__close_session": False,
}

TOOL_PERMISSIONS: dict = {
    "default": "allow",
    "rules": [
        {"id": "deny-sensitive-files", "effect": "deny", "tool": "*",
         "paths": ["./.env", "./.env.*", "./secrets/**", "./.git/**"]},
        {"id": "deny-rm-rf", "effect": "deny", "tool": "bash",
         "commands": ["rm -rf *", "rm -rf /*"]},
    ],
}

DESCRIPTION = (
    "编排者：替用户起、盯、验收执行会话，自己不写代码。"
    "系统提示词来自 plugins/steward/orchestrator_prompt.md，用 register_orchestrator.py 注册或更新。"
)


def build_config() -> dict:
    """A fresh copy of CONFIG, nested dicts included, for one template."""
    return {
        "vision": True,
        "compression_token_threshold": 600000,
        "plugins": {"steward": {"enabled": True}},
        "tool_permissions": {"default": "allow", "rules": [dict(r) for r in TOOL_PERMISSIONS["rules"]]},
        "tool_approvals": dict(TOOL_APPROVALS),
    }


def template(name: str, model: str, prompt: str, agent_id: str | None = None) -> AgentTemplate:
    fields: dict = {
        "name": name,
        "description": DESCRIPTION,
        "agent_type": AgentType.TOOL_USE,
        "system_prompt": prompt,
        "tool_names": list(TOOL_NAMES),
        "config": build_config(),
        "openai_model": model,
    }
    if agent_id is not None:
        fields["id"] = agent_id
    return AgentTemplate(**fields)


def open_db():
    """The database the backend uses, per DB_TYPE. Returns (db, close)."""
    db_type = os.getenv("DB_TYPE", get_settings().db_type).lower()
    if db_type == "sqlite":
        from app.db.sqlite import SqliteDatabase
        db = SqliteDatabase(get_settings().sqlite_path)
        return db, db.close
    if db_type == "mysql":
        from app.db.mysql import MySqlDatabase
        db = MySqlDatabase(get_settings())
        return db, db.close
    raise SystemExit(f"Unsupported DB_TYPE: {db_type!r} (only sqlite and mysql)")


async def find(db, name: str, agent_id: str | None) -> AgentTemplate | None:
    if agent_id is not None:
        try:
            return await db.get_agent(agent_id)
        except KeyError:
            return None
    for agent in await db.list_agents():
        if agent.name == name:
            return agent
    return None


async def register(name: str = DEFAULT_NAME, model: str = DEFAULT_MODEL,
                   agent_id: str | None = None) -> tuple[AgentTemplate, bool]:
    """Write the template; returns (template, created?)."""
    prompt = PROMPT_FILE.read_text(encoding="utf-8")
    if not prompt.strip():
        raise SystemExit(f"{PROMPT_FILE} is empty; refusing to register an empty prompt")
    db, close = open_db()
    if hasattr(db, "connect"):
        await db.connect()
    try:
        existing = await find(db, name, agent_id)
        if existing is None:
            created = await db.create_agent(template(name, model, prompt, agent_id))
            return created, True
        # update_agent skips None fields, so every field is passed on purpose.
        updated = await db.update_agent(
            existing.id,
            name=name,
            description=DESCRIPTION,
            system_prompt=prompt,
            tool_names=list(TOOL_NAMES),
            config=build_config(),
            openai_model=model,
        )
        return updated, False
    finally:
        await close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--name", default=DEFAULT_NAME, help=f"template name (default {DEFAULT_NAME!r})")
    parser.add_argument("--model", default=DEFAULT_MODEL, help=f"openai_model (default {DEFAULT_MODEL!r})")
    parser.add_argument("--id", dest="agent_id", default=None,
                        help="fixed template id; an existing template with this id is updated")
    args = parser.parse_args(argv)
    agent, created = asyncio.run(register(args.name, args.model, args.agent_id))
    verb = "Created" if created else "Updated"
    print(f"{verb} agent {agent.id} ({agent.name}): model={agent.openai_model}, "
          f"{len(agent.tool_names)} tools, prompt {len(agent.system_prompt)} chars from {PROMPT_FILE.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
