"""The built-in agent templates, kept as files under backend/agents/.

Each template is a directory backend/agents/<id>/ holding agent.yaml and
prompt.md, in exactly the shape app.core.agent_files reads for a user's
file-backed template (same ALLOWED_KEYS, no id inside the YAML). The
database backends turn them into rows on startup: a fresh database gets
all of them, an older one gets the ids it is still missing, and an id the
user has taken over as {AUGENTIA_HOME}/agents/<id> is skipped so the file
layer stays the only source for it.

The files are only seed data. Nothing here changes how a template is read
at runtime: AgentFileOverlay still looks at {AUGENTIA_HOME}/agents alone,
so a row seeded from here behaves like any other table-backed template
(the user can edit or delete it; it is not shadowed by backend/agents/).

The browser template (agent-browser-chrome-001) is not here: its prompt is
built at startup from the Codex plugin that happens to be installed, so it
cannot be a static file. See seed_browser.py.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from app.models.domain import AgentTemplate, AgentType

logger = logging.getLogger("augentia.seed_agents")

# Resolved from this file, never from the process cwd: the server is started
# from backend/ but the test scripts and reset_db.py may run from anywhere.
SEED_AGENTS_DIR = Path(__file__).resolve().parents[2] / "agents"


def _seed_agent_ids() -> list[str]:
    if not SEED_AGENTS_DIR.is_dir():
        return []
    return sorted(p.name for p in SEED_AGENTS_DIR.iterdir()
                  if p.is_dir() and not p.name.startswith("."))


def _row_from_template(template: AgentTemplate) -> dict[str, Any]:
    """The dict shape sqlite.py / mysql.py insert (and reset_db.py reads)."""
    return {
        "id": template.id,
        "name": template.name,
        "description": template.description,
        "agent_type": template.agent_type.value,
        "system_prompt": template.system_prompt,
        "tool_names": list(template.tool_names),
        "openai_model": template.openai_model,
        "openai_base_url": template.openai_base_url,
        "openai_api_format": template.openai_api_format,
        "config": dict(template.config or {}),
    }


def load_seed_rows() -> list[dict[str, Any]]:
    """Every template under backend/agents/, as rows, in id order.

    The files are read through app.core.agent_files' own loader, so a seed
    template obeys exactly the rules a user's file-backed template does
    (allowed keys, prompt file, tool names, config). A template that does
    not parse or validate is a packaging bug, so it is raised (AgentFileError,
    a ValueError) rather than skipped: a server must not start with a broken
    built-in template and no sign of it.
    """
    # Imported here, not at module top: agent_files imports the tool
    # registry, the task tools import app.db.deps, and deps imports
    # app.db.mock, which imports this module.
    from app.core.agent_files import load_agent_dir
    return [_row_from_template(load_agent_dir(agent_id, SEED_AGENTS_DIR / agent_id))
            for agent_id in _seed_agent_ids()]


_rows_cache: list[dict[str, Any]] | None = None


def seed_agent_rows() -> list[dict[str, Any]]:
    """SEED_AGENT_ROWS as a function, for callers that prefer one.

    Read once and kept: the files are part of the repository and do not
    change under a running process.
    """
    global _rows_cache
    if _rows_cache is None:
        _rows_cache = load_seed_rows()
    return _rows_cache


def __getattr__(name: str) -> Any:
    # `from app.db.seed_agents import SEED_AGENT_ROWS` still works, but the
    # files are read on first use instead of at import time. Reading them at
    # import would run the loader while app.db.deps is still initialising
    # (deps -> mock -> seed_agents -> agent_files -> tools -> deps).
    if name == "SEED_AGENT_ROWS":
        return seed_agent_rows()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def seed_agent_templates() -> list[AgentTemplate]:
    return [
        AgentTemplate(
            id=row["id"],
            name=row["name"],
            description=row["description"],
            agent_type=AgentType(row["agent_type"]),
            system_prompt=row["system_prompt"],
            tool_names=list(row.get("tool_names", [])),
            config=dict(row.get("config", {})),
            openai_model=row.get("openai_model", "gpt-4o"),
            openai_base_url=row.get("openai_base_url"),
            openai_api_format=row.get("openai_api_format") or "chat",
        )
        for row in seed_agent_rows()
    ]
