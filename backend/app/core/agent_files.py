"""Agent templates that live as files instead of rows in the agents table.

Layout: {AUGENTIA_HOME}/agents/<id>/agent.yaml plus prompt.md (or the file
agent.yaml names in system_prompt_file). The directory name is the template
id, exactly: no alias, no id inside the YAML, so two sources can never
disagree about which template a directory defines.

A template with a directory is file-backed: every read goes to the disk
(no cache), and the agents table is not consulted for it. A template
without one is read from the table as before. So exporting a template to
a file takes it over, and removing the directory hands it back.

A file-backed template that does not parse or does not pass the same
validation as a save is an error, never silently skipped or replaced by
a stale table row: reading it raises AgentFileError. Single-template
paths turn that into HTTP 422 (or an ERROR session); the list endpoint
shows a placeholder with state="error" so one broken file does not hide
every other template.

AgentFileOverlay wraps an IAgentDatabase and adds exactly that: its
get_agent / list_agents ask the files first, create_agent / update_agent /
delete_agent refuse a file-backed id, and everything else passes through.

The same loader (load_agent_dir) also reads the templates the repository
ships under backend/agents/<id>/, which app.db.seed_agents turns into seed
rows. Those files are only a source of seed data: they never shadow a row
at read time, the overlay above only looks at {AUGENTIA_HOME}/agents.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from app.core.agent_validation import validate_config, validate_template_fields, validate_tools
from app.models.domain import AgentTemplate, AgentType

logger = logging.getLogger("augentia.agent_files")

AGENT_FILE = "agent.yaml"
DEFAULT_PROMPT_FILE = "prompt.md"
# The only top-level keys agent.yaml may have. Everything else is a mistake
# (a typo, a key from another system) and is refused, not ignored.
ALLOWED_KEYS = frozenset({
    "name", "description", "agent_type", "model", "base_url", "api_format",
    "tool_names", "config", "system_prompt_file",
})
# Keys that would make the file disagree with where it lives.
FORBIDDEN_KEYS = frozenset({"id", "system_prompt", "system_prompt_id", "created_at"})


class AgentFileError(ValueError):
    """A file-backed agent template could not be read or is not valid.

    `path` is the agent.yaml (or prompt file) the problem is in, so the
    message can tell the user which file to fix. A ValueError, so the
    places that already treat a bad template as a configuration error
    (get_or_rehydrate) handle it without new branches.
    """

    def __init__(self, path: Path | str, reason: str) -> None:
        self.path = str(path)
        self.reason = reason
        super().__init__(f"{self.path}: {reason}")


def agents_root() -> Path:
    from app.config import get_settings
    return Path(get_settings().augentia_home).expanduser() / "agents"


def agent_dir(agent_id: str) -> Path:
    return agents_root() / agent_id


def is_file_backed(agent_id: str) -> bool:
    """True when a directory {home}/agents/<id> exists, whatever it holds:
    a broken file is still "managed by a file", so PUT/DELETE refuse it."""
    if not agent_id or "/" in agent_id or "\\" in agent_id or agent_id in (".", ".."):
        return False
    return agent_dir(agent_id).is_dir()


def list_file_backed_ids() -> list[str]:
    root = agents_root()
    if not root.is_dir():
        return []
    return _agent_dir_ids(root)


def _agent_dir_ids(root: Path) -> list[str]:
    """The template ids under an agents root: one per directory, dot-dirs skipped."""
    if not root.is_dir():
        return []
    return sorted(p.name for p in root.iterdir() if p.is_dir() and not p.name.startswith("."))


def _utf8_text(path: Path) -> str:
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        raise AgentFileError(path, "prompt file is missing") from None
    except OSError as e:
        raise AgentFileError(path, f"cannot read prompt file: {e}") from e
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as e:
        raise AgentFileError(path, f"prompt file is not valid UTF-8: {e}") from e


def _prompt_path(yaml_path: Path, prompt_file: Any, base: Path) -> Path:
    if prompt_file is None:
        prompt_file = DEFAULT_PROMPT_FILE
    if not isinstance(prompt_file, str) or not prompt_file.strip():
        raise AgentFileError(yaml_path, "system_prompt_file must be a file name")
    candidate = Path(prompt_file)
    if candidate.is_absolute():
        raise AgentFileError(yaml_path, "system_prompt_file must be relative to the agent directory")
    base = base.resolve()
    resolved = (base / candidate).resolve()
    # A name like ../../elsewhere/prompt.md must not read outside <id>/.
    if resolved != base and base not in resolved.parents:
        raise AgentFileError(yaml_path, "system_prompt_file escapes the agent directory")
    if resolved.is_dir():
        raise AgentFileError(yaml_path, "system_prompt_file is a directory")
    return resolved


def load_agent_dir(agent_id: str, directory: Path) -> AgentTemplate:
    """The template one agent directory defines, read from disk right now.

    `directory` is the agent directory itself (where agent.yaml lives); the
    id is passed in separately because it is not allowed inside the YAML.
    The same loader serves both roots: {AUGENTIA_HOME}/agents/<id> (the
    file-backed templates) and the repository's backend/agents/<id> (the
    seed templates), so one set of rules reads both.

    Raises AgentFileError for anything wrong with the directory: unreadable
    or malformed YAML, a key that is not allowed, a prompt file that is
    missing or not text, or tool names / config / api_format that the API
    would refuse too. Never falls back to the table: a file that is there
    but wrong is the user's problem to fix, not something to paper over.
    """
    directory = Path(directory)
    yaml_path = directory / AGENT_FILE
    if not yaml_path.is_file():
        raise AgentFileError(yaml_path, f"{AGENT_FILE} is missing")
    try:
        raw = yaml.safe_load(yaml_path.read_bytes())
    except yaml.YAMLError as e:
        raise AgentFileError(yaml_path, f"invalid YAML: {e}") from e
    except OSError as e:
        raise AgentFileError(yaml_path, f"cannot read: {e}") from e
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise AgentFileError(yaml_path, "agent.yaml must be a mapping")

    unknown = sorted(k for k in raw if k not in ALLOWED_KEYS)
    if unknown:
        raise AgentFileError(
            yaml_path,
            f"unknown key(s) {unknown}; allowed: {sorted(ALLOWED_KEYS)} "
            "(the id is the directory name; the system prompt is the prompt file)")
    for key in ("name", "description", "agent_type", "model", "base_url", "api_format"):
        if key in raw and raw[key] is not None and not isinstance(raw[key], str):
            raise AgentFileError(yaml_path, f"{key} must be a string")

    name = (raw.get("name") or "").strip()
    if not name:
        raise AgentFileError(yaml_path, "name is required and must not be empty")
    agent_type = (raw.get("agent_type") or AgentType.TOOL_USE.value).strip()
    try:
        agent_type_enum = AgentType(agent_type)
    except ValueError:
        raise AgentFileError(
            yaml_path, f"agent_type {agent_type!r} is not one of {[t.value for t in AgentType]}") from None

    tool_names = raw.get("tool_names") or []
    if not isinstance(tool_names, list) or not all(isinstance(t, str) for t in tool_names):
        raise AgentFileError(yaml_path, "tool_names must be a list of tool names")
    config = raw.get("config") or {}
    if not isinstance(config, dict):
        raise AgentFileError(yaml_path, "config must be a mapping")

    prompt_path = _prompt_path(yaml_path, raw.get("system_prompt_file"), directory)
    system_prompt = _utf8_text(prompt_path)
    if not system_prompt.strip():
        raise AgentFileError(prompt_path, "prompt file is empty")

    # The same checks a save through the API runs, with the same wording.
    try:
        validate_template_fields(tool_names, config, raw.get("api_format"))
    except ValueError as e:
        raise AgentFileError(yaml_path, str(e)) from e

    try:
        created_at = datetime.fromtimestamp(yaml_path.stat().st_mtime, tz=timezone.utc)
    except OSError:
        created_at = datetime.now(timezone.utc)

    model = (raw.get("model") or "gpt-4o").strip() or "gpt-4o"
    return AgentTemplate(
        id=agent_id,
        name=name,
        description=(raw.get("description") or "").strip(),
        agent_type=agent_type_enum,
        system_prompt=system_prompt,
        system_prompt_id=None,
        tool_names=tool_names,
        config=config,
        openai_model=model,
        openai_base_url=(raw.get("base_url") or None),
        openai_api_format=(raw.get("api_format") or "chat"),
        created_at=created_at,
        source="file",
        path=str(yaml_path),
        state="loaded",
        error=None,
    )


def load_agent_file(agent_id: str) -> AgentTemplate:
    """The template a file-backed id defines, read from disk right now.

    Raises AgentFileError for anything wrong with the directory: unreadable
    or malformed YAML, a key that is not allowed, a prompt file that is
    missing or not text, or tool names / config / api_format that the API
    would refuse too. Never falls back to the table: a file that is there
    but wrong is the user's problem to fix, not something to paper over.
    """
    return load_agent_dir(agent_id, agent_dir(agent_id))


def error_placeholder(agent_id: str, error: AgentFileError) -> AgentTemplate:
    """What the list shows for a file-backed id whose file is broken: enough
    to name the template and the problem, nothing a session could run on."""
    return AgentTemplate(
        id=agent_id,
        name=agent_id,
        description=f"[agent file error] {error.reason}",
        agent_type=AgentType.TOOL_USE,
        system_prompt="",
        system_prompt_id=None,
        tool_names=[],
        config={},
        openai_model="gpt-4o",
        openai_api_format="chat",
        source="file",
        path=error.path,
        state="error",
        error=error.reason,
    )


def read_file_backed(agent_id: str) -> AgentTemplate | None:
    """The template from its file, or None when the id has no directory."""
    if not is_file_backed(agent_id):
        return None
    return load_agent_file(agent_id)


def managed_by_error(agent_id: str) -> AgentFileError | None:
    """The reason a write to this id must be refused, or None when the
    table owns it. A directory with a broken file is still file-managed."""
    if not is_file_backed(agent_id):
        return None
    return AgentFileError(agent_dir(agent_id) / AGENT_FILE,
                          f"agent {agent_id!r} is managed by this file; edit it, "
                          "or remove the directory to hand the template back to the database")


class AgentFileOverlay:
    """IAgentDatabase with the file layer in front of the agents table.

    Only the five agent methods change; sessions, messages, prompts and
    everything else go to the wrapped database untouched. The overlay is
    what get_db() hands out, so every caller that reads an agent template
    (session creation, rehydration, branches, the steward tools) sees a
    file-backed template without knowing the files exist.
    """

    def __init__(self, db: Any) -> None:
        self._db = db

    # ---- agents: files first ----

    async def get_agent(self, agent_id: str) -> AgentTemplate:
        template = read_file_backed(agent_id)
        if template is not None:
            return template
        return await self._db.get_agent(agent_id)

    async def list_agents(self) -> list[AgentTemplate]:
        templates: dict[str, AgentTemplate] = {}
        for agent in await self._db.list_agents():
            templates[agent.id] = agent
        for agent_id in list_file_backed_ids():
            try:
                templates[agent_id] = load_agent_file(agent_id)
            except AgentFileError as e:
                # Listed, not hidden: the placeholder says which file is wrong.
                templates[agent_id] = error_placeholder(agent_id, e)
        return list(templates.values())

    async def create_agent(self, template: AgentTemplate) -> AgentTemplate:
        if is_file_backed(template.id):
            raise AgentFileError(agent_dir(template.id) / AGENT_FILE,
                                 f"agent id {template.id!r} already exists as a file-backed template")
        return await self._db.create_agent(template)

    async def update_agent(self, agent_id: str, **kwargs: Any) -> AgentTemplate:
        reason = managed_by_error(agent_id)
        if reason is not None:
            raise reason
        return await self._db.update_agent(agent_id, **kwargs)

    async def delete_agent(self, agent_id: str) -> None:
        reason = managed_by_error(agent_id)
        if reason is not None:
            raise reason
        return await self._db.delete_agent(agent_id)

    async def system_prompt_history(self, prompt_id: str):
        return await self._db.system_prompt_history(prompt_id)

    async def create_session(self, agent_id: str, *args: Any, **kwargs: Any):
        # The databases look the agent up in the agents table to check it
        # exists and to name the session; a file-only template has no row.
        # Reading it here (a broken file raises AgentFileError before any
        # row is written) and handing the template in lets the database
        # skip that lookup. Table-backed ids take the normal path.
        template = read_file_backed(agent_id)
        if template is not None:
            kwargs["agent"] = template
        return await self._db.create_session(agent_id, *args, **kwargs)

    # ---- everything else: the wrapped database ----

    def __getattr__(self, name: str) -> Any:
        return getattr(self._db, name)


def export_template(template: AgentTemplate, *, force: bool = False) -> tuple[Path, Path, bool]:
    """Write one table-backed template as agent.yaml + prompt.md.

    Returns (yaml_path, prompt_path, wrote). Without force an existing
    agent.yaml is left alone and wrote is False. config is dumped as it is
    stored (secrets in plugin defaults included: the file is the user's).
    """
    directory = agent_dir(template.id)
    yaml_path, prompt_path = directory / AGENT_FILE, directory / DEFAULT_PROMPT_FILE
    if yaml_path.exists() and not force:
        return yaml_path, prompt_path, False
    directory.mkdir(parents=True, exist_ok=True)
    prompt_path.write_text(template.system_prompt, encoding="utf-8")
    data: dict[str, Any] = {
        "name": template.name,
        "description": template.description,
        "agent_type": template.agent_type.value,
        "model": template.openai_model,
        "tool_names": list(template.tool_names),
        "config": template.config or {},
    }
    if template.openai_base_url:
        data["base_url"] = template.openai_base_url
    if template.openai_api_format and template.openai_api_format != "chat":
        data["api_format"] = template.openai_api_format
    yaml_path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True, default_flow_style=False),
        encoding="utf-8")
    return yaml_path, prompt_path, True
