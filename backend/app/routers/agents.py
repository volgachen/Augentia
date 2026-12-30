from typing import List
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from app.db.interface import IAgentDatabase
from app.db.deps import get_db
from app.models.domain import AgentTemplate, AgentType
import app.adapters.tools  # noqa: F401 — triggers tool registration
from app.adapters.tools.registry import is_plugin_tool_name, list_available
from app.plugins import session_settings
from app.plugins.host import get_plugin_host
from app.adapters.tools.permissions import validate_tool_permissions_config
from app.adapters.model_params import resolve_model_params, validate_api_format
from app.core.session_config_validation import validate_tool_limit_exempt_tools

router = APIRouter(prefix="/agents", tags=["agents"])


class CreateAgentRequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = ""
    agent_type: AgentType
    system_prompt: str = ""
    tool_names: list[str] = Field(default_factory=list)
    config: dict = Field(default_factory=dict)
    openai_model: str = "gpt-4o"
    openai_base_url: str | None = None
    # "chat" (/chat/completions) or "responses" (/responses).
    openai_api_format: str = "chat"


class UpdateAgentRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = None
    system_prompt: str | None = None
    tool_names: list[str] | None = None
    config: dict | None = None
    openai_model: str | None = None
    openai_base_url: str | None = None
    openai_api_format: str | None = None


def _validate_api_format(value) -> None:
    try:
        validate_api_format(value, "openai_api_format", nullable=False)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


def _validate_tools(names: list[str]) -> None:
    # Plugin tools ("<plugin_id>__<tool>") may be listed while their plugin is
    # disabled or not installed; the session then starts without them.
    available = list_available()
    unknown = [n for n in names if n not in available and not is_plugin_tool_name(n)]
    if unknown:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown tools: {unknown}. Available: {available}",
        )


def _validate_config(config: dict, old_plugins: dict | None = None) -> None:
    # Only the CAgent engine is left; the key may still be written as "cagent".
    if config.get("engine", "cagent") != "cagent":
        raise HTTPException(
            status_code=400,
            detail="config.engine: the legacy engine has been removed; omit the key or use \"cagent\"",
        )
    approvals = config.get("tool_approvals", {})
    if not isinstance(approvals, dict):
        raise HTTPException(
            status_code=400,
            detail="config.tool_approvals must be an object mapping tool name -> bool",
        )
    _validate_tools(list(approvals.keys()))
    bad = [k for k, v in approvals.items() if not isinstance(v, bool)]
    if bad:
        raise HTTPException(
            status_code=400,
            detail=f"config.tool_approvals values must be booleans; got non-bool for: {bad}",
        )
    if "plugins" in config:
        # Defaults copied into each new session of this agent; checked like a
        # session's plugins section (unknown / not installed plugins pass).
        try:
            config["plugins"] = session_settings.prepare_for_write(
                get_plugin_host(), config["plugins"], old_plugins)
        except session_settings.SessionPluginsError as e:
            raise HTTPException(status_code=400, detail={"message": "invalid plugin config", "errors": e.errors})
    try:
        validate_tool_permissions_config(config.get("tool_permissions"))
        # model_params / compression_model_params: same check the engines run
        # at session start, surfaced as a 400 when the agent is saved.
        resolve_model_params(config)
        # Summarizer wire format; unset follows the session's format.
        validate_api_format(config.get("compression_api_format"), "config.compression_api_format")
        # Tools that keep running once tool_limit_at is reached (a list of
        # names; a bare string would be read as a substring test by CAgent).
        # Same check as the session config, so an invalid agent template is
        # refused here rather than failing every session built from it.
        validate_tool_limit_exempt_tools(config.get("tool_limit_exempt_tools"))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


def _masked(agent: AgentTemplate) -> AgentTemplate:
    """Agent with x-secret values in its plugin defaults masked."""
    masked = session_settings.mask_config(get_plugin_host(), agent.config or {})
    if masked is agent.config:
        return agent
    return agent.model_copy(update={"config": masked})


@router.get("", response_model=List[AgentTemplate])
async def list_agents(db: IAgentDatabase = Depends(get_db)):
    return [_masked(a) for a in await db.list_agents()]


@router.post("", response_model=AgentTemplate, status_code=201)
async def create_agent(
    body: CreateAgentRequest,
    db: IAgentDatabase = Depends(get_db),
):
    _validate_tools(body.tool_names)
    _validate_config(body.config)
    _validate_api_format(body.openai_api_format)
    template = AgentTemplate(**body.model_dump())
    return _masked(await db.create_agent(template))


@router.get("/{agent_id}", response_model=AgentTemplate)
async def get_agent(agent_id: str, db: IAgentDatabase = Depends(get_db)):
    try:
        return _masked(await db.get_agent(agent_id))
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.put("/{agent_id}", response_model=AgentTemplate)
async def update_agent(
    agent_id: str,
    body: UpdateAgentRequest,
    db: IAgentDatabase = Depends(get_db),
):
    try:
        agent = await db.get_agent(agent_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))

    if body.tool_names is not None:
        _validate_tools(body.tool_names)
    if body.config is not None:
        _validate_config(body.config, session_settings.plugins_section(agent.config))
    if body.openai_api_format is not None:
        _validate_api_format(body.openai_api_format)

    return _masked(await db.update_agent(agent_id, **body.model_dump(exclude_unset=True)))


@router.get("/{agent_id}/system-prompt/history")
async def get_agent_system_prompt_history(agent_id: str, db: IAgentDatabase = Depends(get_db)):
    """Versions of this agent template's system prompt, newest first."""
    try:
        agent = await db.get_agent(agent_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    if not agent.system_prompt_id:
        return []
    return await db.system_prompt_history(agent.system_prompt_id)


@router.delete("/{agent_id}", status_code=204)
async def delete_agent(agent_id: str, db: IAgentDatabase = Depends(get_db)):
    try:
        await db.get_agent(agent_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))

    await db.delete_agent(agent_id)
